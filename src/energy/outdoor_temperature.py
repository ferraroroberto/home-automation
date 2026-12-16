"""Hourly outdoor temperature at home, recent past and coming week.

One keyless Open-Meteo request (the weather tile's source) returns
:data:`PAST_DAYS` days back and :data:`FORECAST_DAYS` ahead in the home zone,
so a past day and a coming one read the same way. Past hours are Open-Meteo's
own record of what happened; future ones are its forecast, and
:attr:`OutdoorTemperatures.forecast_from` says where one turns into the other.

The answer is kept for :data:`CACHE_S`: hourly values do not move faster, and a
page switching between days must not cost a request per switch. A failed read
is never cached, and returns ``None`` rather than raising.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from src.local_time import HOME_TZ
from src.location_config import load_location_config

logger = logging.getLogger(__name__)

_OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
_TIMEOUT_S = 8.0
#: Open-Meteo's forecast endpoint keeps 92 days of past hours.
PAST_DAYS = 92
#: Today plus the coming week.
FORECAST_DAYS = 8
CACHE_S = 3600.0

_cache: Optional[Tuple[float, "OutdoorTemperatures"]] = None


@dataclass(frozen=True)
class OutdoorTemperatures:
    """Hourly °C per local date, 24 slots, ``None`` where a value is missing."""

    hourly: Dict[date, List[Optional[float]]]
    #: The first local date whose hours are forecast rather than recorded.
    forecast_from: date

    def mean(self, day: date) -> Optional[float]:
        """The day's mean, ``None`` unless at least 20 of its hours are known."""
        values = [v for v in self.hourly.get(day, []) if v is not None]
        return round(sum(values) / len(values), 1) if len(values) >= 20 else None


def parse_hourly(data: Dict[str, Any], today: date) -> OutdoorTemperatures:
    """Group Open-Meteo's ``hourly`` arrays by local date and hour."""
    hourly = data.get("hourly") or {}
    by_day: Dict[date, List[Optional[float]]] = {}
    for stamp, value in zip(hourly.get("time") or [], hourly.get("temperature_2m") or []):
        try:
            when = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            continue
        slots = by_day.setdefault(when.date(), [None] * 24)
        slots[when.hour] = None if value is None else float(value)
    return OutdoorTemperatures(by_day, today)


async def fetch_outdoor_temperatures(today: Optional[date] = None) -> Optional[OutdoorTemperatures]:
    """The cached hourly outdoor temperatures, or ``None`` when they cannot be read."""
    global _cache
    if _cache is not None and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[1]
    location = load_location_config()
    if location is None:
        logger.info("ℹ️ Outdoor temperature: no home location configured")
        return None
    params = {
        "latitude": location.lat,
        "longitude": location.lon,
        "hourly": "temperature_2m",
        "past_days": PAST_DAYS,
        "forecast_days": FORECAST_DAYS,
        "timezone": HOME_TZ.key,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(_OPEN_METEO_URL, params=params) as resp:
                resp.raise_for_status()
                data = await resp.json()
    except Exception as exc:  # noqa: BLE001 — the day plan still draws without it
        logger.warning("⚠️ Outdoor temperature could not be read: %s", exc)
        return None
    result = parse_hourly(data, today or datetime.now(HOME_TZ).date())
    if not result.hourly:
        logger.warning("⚠️ Outdoor temperature: the answer held no hours")
        return None
    _cache = (time.monotonic(), result)
    return result

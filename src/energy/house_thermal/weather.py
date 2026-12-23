"""Hourly outdoor weather at home, kept in a private file so a later fit can reach further back.

Open-Meteo's forecast endpoint (the weather tile's source) returns the past 92 days.
Each run adds what it returns to the file, new values replacing old ones.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiohttp
import numpy as np

from src._atomic_json import write_json_atomic
from src.energy.solar.sun_position import sun_position
from src.location_config import LocationConfig

logger = logging.getLogger(__name__)

_URL = "https://api.open-meteo.com/v1/forecast"
_TIMEOUT_S = 20.0
_PAST_DAYS = 92
FIELDS = ("temperature_2m", "direct_normal_irradiance", "diffuse_radiation", "shortwave_radiation", "soil_temperature_54cm")
_GROUND_REFLECTS = 0.2
# The soil under a house lags the open field's by about a month.
_GROUND_LAG_H = 30 * 24


class WeatherError(ValueError):
    """The weather for the requested hours is not available; the message says why."""


@dataclass(frozen=True)
class Weather:
    """One value an hour; irradiance in W/m²."""

    hours: np.ndarray
    outdoor: np.ndarray
    ground: np.ndarray
    direct: np.ndarray
    diffuse: np.ndarray
    level: np.ndarray
    azimuth: np.ndarray
    elevation: np.ndarray

    def on_surface(self, azimuth_deg: Optional[float]) -> np.ndarray:
        """Sun on a wall facing ``azimuth_deg``, or on the roof when it is ``None``."""
        if azimuth_deg is None:
            return self.level
        height = np.radians(self.elevation)
        facing = np.cos(height) * np.cos(np.radians(self.azimuth - azimuth_deg))
        beam = self.direct * np.where(self.elevation > 0, np.clip(facing, 0, None), 0.0)
        return beam + 0.5 * self.diffuse + 0.5 * _GROUND_REFLECTS * self.level


def update_weather_file(path: Path, location: LocationConfig) -> dict[str, list[Optional[float]]]:
    """Add the latest 92 days to the file and return all of it, keyed by epoch second."""
    known: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    try:
        fresh = asyncio.run(_fetch(location))
    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
        if not known:
            raise WeatherError(f"The weather could not be read: {err or type(err).__name__}") from err
        logger.warning("⚠️ The weather could not be read (%s); using the %d hours on file", err or type(err).__name__, len(known))
        return known
    known.update(parse_hours(fresh))
    write_json_atomic(path, known)
    return known


async def _fetch(location: LocationConfig) -> dict[str, Any]:
    params = {"latitude": location.lat, "longitude": location.lon, "hourly": ",".join(FIELDS),
              "past_days": _PAST_DAYS, "forecast_days": 1, "timezone": "UTC"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_TIMEOUT_S)) as session:
        async with session.get(_URL, params=params) as response:
            response.raise_for_status()
            return await response.json()


def parse_hours(answer: dict[str, Any]) -> dict[str, list[Optional[float]]]:
    """Open-Meteo's parallel arrays as one row an hour, in the order of :data:`FIELDS`."""
    hourly = answer["hourly"]
    stamps = [int(datetime.fromisoformat(t).replace(tzinfo=timezone.utc).timestamp()) for t in hourly["time"]]
    return {str(ts): [hourly[field][i] for field in FIELDS] for i, ts in enumerate(stamps)}


def weather_for(known: dict[str, list[Optional[float]]], hours: np.ndarray, location: LocationConfig) -> Weather:
    """The rows for ``hours``; raises :class:`WeatherError` when one is missing."""
    # Open-Meteo stamps irradiance at the end of the hour it averages, so an hour's own sun is on the next stamp.
    rows = [known.get(str(int(h))) for h in hours]
    ends = [known.get(str(int(h) + 3600)) or row for h, row in zip(hours, rows)]
    gaps = [int(h) for h, row, end in zip(hours, rows, ends) if row is None or None in row or None in end]
    if gaps:
        raise WeatherError(f"No weather for {len(gaps)} of {len(hours)} hours, the first at {datetime.fromtimestamp(gaps[0], timezone.utc):%Y-%m-%d %H:%M} UTC")
    soil = [np.mean(_soil_before(known, int(h))) for h in hours]
    now, end = np.array(rows, dtype=float), np.array(ends, dtype=float)
    sun = [sun_position(float(h) + 1800, location.lat, location.lon) for h in hours]
    return Weather(
        hours=hours, outdoor=now[:, 0], ground=np.array(soil), direct=end[:, 1], diffuse=end[:, 2], level=end[:, 3],
        azimuth=np.array([s.azimuth_deg for s in sun]), elevation=np.array([s.elevation_deg for s in sun]),
    )


def _soil_before(known: dict[str, list[Optional[float]]], hour: int) -> list[float]:
    """The soil temperature of the month up to ``hour``, as far back as the file goes."""
    rows = (known.get(str(hour - back * 3600)) for back in range(0, _GROUND_LAG_H, 24))
    return [row[4] for row in rows if row and row[4] is not None]


def boundary_temperatures(weather: Weather, neighbour_c: float) -> np.ndarray:
    """Outdoors, ground and next door for each hour (hours, 3)."""
    # Next door is heated in winter and follows the outdoor week when that is warmer.
    week = np.array([weather.outdoor[max(0, i - 167):i + 1].mean() for i in range(len(weather.outdoor))])
    return np.column_stack([weather.outdoor, weather.ground, np.maximum(neighbour_c, week)])


def ac_efficiency(outdoor: np.ndarray, assumed: dict[str, float]) -> np.ndarray:
    """Heat per unit of electricity at each hour's outdoor temperature."""
    return np.clip(assumed["cop_at_7c"] + assumed["cop_per_c"] * (outdoor - 7.0), 2.0, 5.0)



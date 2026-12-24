"""Tesla API: GET-only car routes from the local store, and the owner's settings.

``GET /api/tesla`` backs the Devices car card: whether the car is set up,
its latest stored sample, the last state seen and the last known position,
labelled from the owner's saved places without any outside lookup. ``GET /api/tesla/history``
and ``GET /api/tesla/sessions`` back the card's history sheet: per-week or
per-month figures, one day's figures with its drives and charging, and the
latest drives and charging sessions. A drive names its two ends and carries
its route's summary (stops, top and average speed, who recorded it), with no
coordinates. ``GET /api/tesla/drives/{start_ts}/route`` is the one route that
serves a drive's points, for the route view the owner opens from its row.

No route here calls Tesla: the sampler (``app/webapp/tesla_sampler.py``) is
the only reader of the car, and these routes read what it stored. ``router``
has no write, wake or command route, and ``tests/api/test_tesla_api.py`` fails
if one is added.

``settings_router`` serves Settings › Tesla and charger: ``GET`` and ``PUT
/api/settings/tesla`` read and save this app's own settings, never the car's.
The body says whether each secret is set, never its value, and carries the
month's request count, its cost and what the budget guard is doing. A count
that cannot be read makes ``budget`` null (unknown), never zero.

Until the Fleet API app and an owner login exist the store is never opened,
so an unconfigured install creates no database, and every route answers
``configured: false`` with nothing to show. The client's error text is
not passed on: it can carry request detail, and the card only needs the
state word.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict
from datetime import date, datetime
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.webapp.routers.car.charger import CHARGER_SNAPSHOT
from src.devices.car import tesla_auth, tesla_budget, tesla_history
from src.devices.car.charger_client import ChargerStatus
from src.devices.car.tesla_client import VehicleState
from src.devices.car.tesla_settings import (
    LIMITS,
    TeslaSettings,
    credentials_set,
    load_tesla_settings,
    save_tesla_settings,
)
from src.local_time import HOME_TZ
from src.pools import HOT_POLL, ON_DEMAND, run_in
from src.presence.presence_places import load_presence_places, resolve_place

logger = logging.getLogger(__name__)

# Outside these a day's midnight cannot be turned into a timestamp on Windows.
_FIRST_DAY, _LAST_DAY = date(2000, 1, 1), date(2100, 1, 1)

router = APIRouter()
settings_router = APIRouter()


def _configured() -> bool:
    """Whether the car is set up; when it is, the store has its tables."""
    if not tesla_auth.is_configured(tesla_auth.load_app_config()):
        return False
    tesla_history.init_db()  # a fresh database has no tables yet
    return True


def _location() -> Optional[Dict[str, Any]]:
    """The last known position for the card, or ``None`` when none was ever read.

    ``place`` is "At home", a saved place's name, "Away", or ``None`` when no
    home location is set to compare against. No geocoding service is asked:
    the coordinates leave only when the owner taps the row.
    """
    position = tesla_history.last_position()
    if position is None:
        return None
    place: Optional[str] = "At home"
    if not position.at_home:
        place = resolve_place(latitude=position.lat, longitude=position.lon, at_home=False,
                              has_location=True, places=load_presence_places())
        if position.at_home is None and place == "Away":
            place = None
    return {"ts": position.ts, "lat": position.lat, "lon": position.lon, "place": place}


def _status() -> Dict[str, Any]:
    settings = load_tesla_settings()
    out: Dict[str, Any] = {
        "configured": _configured(),
        "sampler_enabled": settings.enabled,
        "usable_kwh": settings.usable_kwh,
        "sample": None,
        "state": None,
        "awake": False,
        "checked_at": None,
        "location": None,
    }
    if out["configured"]:
        latest = tesla_history.latest()
        out.update(sample=latest["sample"], state=latest["state"], checked_at=latest["checked_at"],
                   awake=latest["state"] == VehicleState.ONLINE, location=_location())
    return out


@router.get("/api/tesla")
async def get_tesla() -> Dict[str, Any]:
    """Whether the car is set up, its latest sample, last state and last known position."""
    return await run_in(HOT_POLL, _status)



def _history(period: str, day: Optional[date]) -> Dict[str, Any]:
    configured = _configured()
    out: Dict[str, Any] = {
        "configured": configured,
        "sampler_enabled": load_tesla_settings().enabled,
        "period": period,
        "buckets": [],
    }
    if period == "day":
        day = day or datetime.now(HOME_TZ).date()
        out.update(date=day.isoformat(), drives=[], charging=[])
        if configured:
            out.update(tesla_history.day_history(day))
    elif configured:
        out["buckets"] = tesla_history.history(period)
    return out


def _sessions(limit: int) -> Dict[str, Any]:
    if not _configured():
        return {"configured": False, "drives": [], "charging": []}
    return {"configured": True, **tesla_history.recent_sessions(limit)}


@router.get("/api/tesla/history")
async def get_tesla_history(
    period: Literal["day", "week", "month"] = "week",
    day: Optional[date] = Query(None, alias="date", ge=_FIRST_DAY, le=_LAST_DAY),
) -> Dict[str, Any]:
    """Km, drive energy and charged energy (home and total) per week or month, oldest first.

    ``period=day`` answers one local day instead (``date``, today when absent):
    its figures plus its own ``drives`` and ``charging``, oldest first.
    """
    return await run_in(HOT_POLL, _history, period, day)


@router.get("/api/tesla/sessions")
async def get_tesla_sessions(limit: int = Query(10, ge=1, le=100)) -> Dict[str, Any]:
    """The latest drives and charging sessions, newest first."""
    return await run_in(HOT_POLL, _sessions, limit)


def _drive_route(start_ts: int) -> Dict[str, Any]:
    if not _configured():
        return {"configured": False}
    detail = tesla_history.drive_route_detail(start_ts)
    if detail is None:
        raise HTTPException(status_code=404, detail="no drive starts then")
    return {"configured": True, **detail}


@router.get("/api/tesla/drives/{start_ts}/route")
async def get_tesla_drive_route(start_ts: int) -> Dict[str, Any]:
    """One drive's route: each device's points, its stops and its speeds."""
    return await run_in(ON_DEMAND, _drive_route, start_ts)


class TeslaSettingsPayload(BaseModel):
    """A partial update from the Settings sheets; an omitted field keeps its value."""

    enabled: Optional[bool] = None
    active_interval_s: Optional[float] = None
    idle_interval_s: Optional[float] = None
    usable_kwh: Optional[float] = None
    home_radius_m: Optional[float] = None
    budget_share: Optional[float] = None


def _budget(settings: TeslaSettings) -> Optional[Dict[str, Any]]:
    """The month against the budget, or ``None`` when the count cannot be read."""
    try:
        usage = tesla_budget.load_usage()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("⚠️ Tesla request count unreadable: %s", exc)
        return None
    status = tesla_budget.evaluate(settings, usage)
    return {
        **asdict(status),
        "today_requests": usage.today,
        "month_requests": usage.month,
        "counted_since": usage.counted_since.isoformat() if usage.counted_since else None,
        "usd_per_request": tesla_budget.USD_PER_REQUEST,
        "allowance_usd": tesla_budget.ALLOWANCE_USD,
        "allowance_requests": tesla_budget.ALLOWANCE_REQUESTS,
    }


def _settings_body(settings: TeslaSettings, charger: ChargerStatus) -> Dict[str, Any]:
    values = asdict(settings)
    name = values.pop("home_charger")
    return {
        "configured": tesla_auth.is_configured(tesla_auth.load_app_config()),
        "credentials": credentials_set(),
        "settings": values,
        "limits": {name: {"min": low, "max": high} for name, (low, high) in LIMITS.items()},
        "budget": _budget(settings),
        "charger": {
            "name": name or None,
            "identified": bool(name),
            "configured": charger.configured,
            "read": charger.reading is not None,
        },
    }


def _read_settings(charger: ChargerStatus) -> Dict[str, Any]:
    return _settings_body(load_tesla_settings(), charger)


def _save_settings(changes: Dict[str, Any], charger: ChargerStatus) -> Dict[str, Any]:
    return _settings_body(save_tesla_settings(changes), charger)


@settings_router.get("/api/settings/tesla")
async def get_tesla_settings() -> Dict[str, Any]:
    """The settings in force, which secrets are set, the month's requests and the charger."""
    charger, _ = await CHARGER_SNAPSHOT.read()
    return await run_in(ON_DEMAND, _read_settings, charger)


@settings_router.put("/api/settings/tesla")
async def update_tesla_settings(body: TeslaSettingsPayload) -> Dict[str, Any]:
    """Save the sent fields; the sampler applies them on its next tick."""
    charger, _ = await CHARGER_SNAPSHOT.read()
    try:
        return await run_in(ON_DEMAND, _save_settings, body.model_dump(exclude_none=True), charger)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

"""The Energy tab's Seasonal ceiling card: ``GET /api/energy/ceiling``.

Today's clear-sky ceiling against the summer solstice, the year's curve, and
each measured day's share of its own ceiling. Read-only and weather-free; the
model is :mod:`src.energy.solar.solar_ceiling`, documented in ``docs/energy/solar-ceiling.md``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter

from src._schedule_store import StoreUnreadableError
from src.energy.meters.energy_history import aggregate
from src.energy.solar.pv_system_config import load_pv_system_config
from src.energy.solar.solar_ceiling import RECENT_DAYS, ceiling_report
from src.local_time import HOME_TZ
from src.location_config import load_location_config

logger = logging.getLogger(__name__)

router = APIRouter()

# Daily buckets to read: the calendar year plus the recent window before it.
_HISTORY_DAYS = 366 + RECENT_DAYS


# A plain ``def``: the first computation for a configuration takes most of a
# second of trigonometry, which belongs on the worker pool, not the event loop.
@router.get("/api/energy/ceiling")
def get_energy_ceiling() -> Dict[str, Any]:
    """The seasonal-ceiling payload, or ``available=False`` with a ``reason``.

    Always 200, like the forecast: an unconfigured array or location is a note
    on the card, never an error. Config is read per request, so an edit in
    the PV system card shows up on the next read.
    """
    try:
        system = load_pv_system_config()
    except StoreUnreadableError as exc:
        logger.warning("⚠️  PV-system config unreadable for the ceiling: %s", exc)
        return {"available": False, "reason": "error"}
    if system is None:
        return {"available": False, "reason": "not_configured"}
    location = load_location_config()
    if location is None:
        return {"available": False, "reason": "no_location"}
    try:
        buckets = aggregate("daily", count=_HISTORY_DAYS)
        today = datetime.now(HOME_TZ).date()
        return ceiling_report(system, location.lat, location.lon, buckets, today, HOME_TZ)
    except Exception as exc:  # noqa: BLE001 — a decorative card, never a 500
        logger.warning("⚠️  Failed to build the seasonal ceiling: %s", exc)
        return {"available": False, "reason": "error"}

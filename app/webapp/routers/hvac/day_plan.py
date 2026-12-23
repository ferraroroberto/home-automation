"""AC day plan API: one day of a preset, room by room, read-only.

``GET /api/hvac/day-plan?date=YYYY-MM-DD&preset=<id>&compare=<id>`` returns
each unit's stretches for the day under the preset (and a second one to
overlay), the hourly outdoor temperature, and the expected room temperature
with the source it came from.

``POST /api/hvac/day-plan/draft`` takes ``{date, settings}``, a draft in the
preset export form, and returns the same plan for it, so the page can redraw
an edit before it is saved. Neither writes anything or contacts a unit.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src._schedule_store import StoreUnreadableError
from src.devices.hvac import hvac_day_plan as day_plan
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.display_names import load_display_names
from src.energy.solar.outdoor_temperature import (
    FORECAST_DAYS,
    OutdoorTemperatures,
    fetch_outdoor_temperatures,
)
from src.local_time import HOME_TZ
from src.pools import ON_DEMAND, run_in

logger = logging.getLogger(__name__)

router = APIRouter()

def _day(value: Optional[str], today: date) -> date:
    if not value:
        return today
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from exc
    earliest = today - timedelta(days=day_plan.LOOKBACK_DAYS)
    latest = today + timedelta(days=FORECAST_DAYS - 1)
    if not earliest <= day <= latest:
        raise HTTPException(
            status_code=400,
            detail=f"date must be between {earliest.isoformat()} and {latest.isoformat()}",
        )
    return day


def _preset(store: presets.PresetStore, preset_id: Optional[str]) -> Optional[presets.Preset]:
    if not preset_id:
        return None
    try:
        return store.get(preset_id)
    except presets.PresetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="no such preset") from exc


def _expected(
    day: date, today: date, outdoor: Optional[OutdoorTemperatures], unit_ids: List[str]
) -> Dict[str, Any]:
    """The recorded comparable day for the expected line, or why there is none.

    Every candidate may be read: one day is a range scan of 24 rollup hours.
    """
    means = {d: outdoor.mean(d) for d in outdoor.hourly} if outdoor else {}
    target_mean = means.get(day)
    for candidate in day_plan.comparable_days(day, today, means, target_mean):
        recorded = day_plan.recorded_day(candidate)
        if day_plan.recorded_enough(recorded, unit_ids):
            return {
                "source": "recorded",
                "date": candidate.isoformat(),
                "outdoor_mean_c": means.get(candidate),
                "rooms": {uid: recorded.get(uid) for uid in unit_ids},
            }
    return {"source": "recorded", "date": None, "outdoor_mean_c": None, "rooms": {}}


def _plan(preset: presets.Preset, day: date, unit_ids: List[str]) -> Dict[str, Any]:
    return {
        "id": preset.id,
        "name": preset.name,
        **day_plan.plan_for_day(preset.settings, day, unit_ids),
    }


@router.get("/api/hvac/day-plan")
async def get_day_plan(
    date: Optional[str] = None,  # noqa: A002 — the query parameter's public name
    preset: Optional[str] = None,
    compare: Optional[str] = None,
) -> Dict[str, Any]:
    today = datetime.now(HOME_TZ).date()
    day = _day(date, today)
    try:
        store = presets.load_store()
    except StoreUnreadableError as exc:
        logger.warning("⚠️ AC day plan: %s", exc)
        raise HTTPException(status_code=500, detail="AC presets could not be read") from exc
    main = _preset(store, preset or store.loaded_id) or (store.presets[0] if store.presets else None)
    if main is None:
        return {"date": day.isoformat(), "presets": [], "plans": [], "units": []}
    second = _preset(store, compare)
    chosen = [main] + ([second] if second is not None and second.id != main.id else [])
    unit_ids = sorted({uid for p in chosen for uid in day_plan.preset_units(p.settings)})

    outdoor = await fetch_outdoor_temperatures(today)
    expected = await run_in(ON_DEMAND, _expected, day, today, outdoor, unit_ids)
    names = load_display_names()
    return {
        "date": day.isoformat(),
        "weekend": day_plan.is_weekend(day),
        "loaded_id": store.loaded_id,
        "presets": [{"id": p.id, "name": p.name} for p in store.presets],
        "outdoor": {
            "available": outdoor is not None and day in outdoor.hourly,
            "hourly": outdoor.hourly.get(day) if outdoor else None,
            "mean_c": outdoor.mean(day) if outdoor else None,
            "forecast": outdoor is not None and day >= outdoor.forecast_from,
        },
        "expected": expected,
        "plans": [_plan(p, day, unit_ids) for p in chosen],
        "units": [{"unit_id": uid, "name": names.get(uid)} for uid in unit_ids],
    }


class Draft(BaseModel):
    """An unsaved edit of a preset: the export form, and the day to plan."""

    date: Optional[str] = None
    settings: Dict[str, Any]


@router.post("/api/hvac/day-plan/draft")
async def plan_draft(payload: Draft) -> Dict[str, Any]:
    day = _day(payload.date, datetime.now(HOME_TZ).date())
    try:
        settings = presets.parse_settings(payload.settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    unit_ids = day_plan.preset_units(settings)
    return {"date": day.isoformat(), **day_plan.plan_for_day(settings, day, unit_ids)}

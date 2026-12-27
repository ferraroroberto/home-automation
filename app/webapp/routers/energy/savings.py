"""Solar savings API: what the panels and the heat pump save against their cost.

``GET /api/energy/solar-savings`` backs the Solar savings sheet of the Energy
tab, computed on each read; ``expected=true`` adds the requested tax breaks.
``GET`` and ``PUT /api/settings/solar-savings`` read and save the owner's
inputs; an input never entered is ``null``, which means unknown.
"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from src.energy.solar import savings
from src.energy.solar.savings_settings import (
    NUMBERS,
    SolarSavingsSettings,
    load_solar_savings_settings,
    save_solar_savings_settings,
)
from src.pools import ON_DEMAND, run_in
from src.savings_model import opportunity_settings

router = APIRouter()


def _body(settings: SolarSavingsSettings) -> Dict[str, Any]:
    return {
        "inputs": settings.to_dict(),
        "limits": {name: {"min": low, "max": high} for name, (low, high) in NUMBERS.items()},
        "opportunity": opportunity_settings(),
    }


def _read_settings() -> Dict[str, Any]:
    return _body(load_solar_savings_settings())


def _save_settings(changes: Dict[str, Any]) -> Dict[str, Any]:
    return _body(save_solar_savings_settings(changes))


@router.get("/api/energy/solar-savings")
async def get_solar_savings(expected: bool = False) -> Dict[str, Any]:
    """Money saved so far, the break-even date and the months."""
    return await run_in(ON_DEMAND, savings.load, expected)


@router.get("/api/settings/solar-savings")
async def get_solar_savings_settings() -> Dict[str, Any]:
    """Every input with its accepted range and the offered opportunity rates."""
    return await run_in(ON_DEMAND, _read_settings)


@router.put("/api/settings/solar-savings")
async def update_solar_savings_settings(changes: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """Save the sent inputs; ``null`` makes one unknown again. A refused value saves nothing."""
    try:
        return await run_in(ON_DEMAND, _save_settings, changes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

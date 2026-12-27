"""EV savings API: what the car costs against the one it replaced.

``GET /api/tesla/savings`` backs the Savings sheet of the Car card: totals,
the break-even date, each month and every priced charge, computed on each read
so an edited input shows at once. It reads the local stores and never calls
Tesla. ``GET`` and ``PUT /api/settings/ev-savings`` read and save the owner's
inputs; an input never entered is ``null``, which means unknown.
"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, HTTPException

from src.devices.car import ev_savings, tesla_auth, tesla_history
from src.devices.car.ev_savings_settings import (
    NUMBERS,
    EvSavingsSettings,
    load_ev_savings_settings,
    save_ev_savings_settings,
)
from src.pools import ON_DEMAND, run_in
from src.savings_model import opportunity_settings

router = APIRouter()


def _configured() -> bool:
    """Whether the car is set up; when it is, the store has its tables."""
    if not tesla_auth.is_configured(tesla_auth.load_app_config()):
        return False
    tesla_history.init_db()
    return True


def _savings() -> Dict[str, Any]:
    if not _configured():
        return {"configured": False}
    return {"configured": True, **ev_savings.load()}


def _body(settings: EvSavingsSettings) -> Dict[str, Any]:
    return {
        "inputs": settings.to_dict(),
        "limits": {name: {"min": low, "max": high} for name, (low, high) in NUMBERS.items()},
        "measured_kwh_per_100km": ev_savings.measured_efficiency() if _configured() else None,
        "opportunity": opportunity_settings(),
    }


def _read_settings() -> Dict[str, Any]:
    return _body(load_ev_savings_settings())


def _save_settings(changes: Dict[str, Any]) -> Dict[str, Any]:
    return _body(save_ev_savings_settings(changes))


@router.get("/api/tesla/savings")
async def get_savings() -> Dict[str, Any]:
    """Money saved so far, the break-even date, the months and every charge."""
    return await run_in(ON_DEMAND, _savings)


@router.get("/api/settings/ev-savings")
async def get_savings_settings() -> Dict[str, Any]:
    """Every input with its accepted range, the measured efficiency and the offered opportunity rates."""
    return await run_in(ON_DEMAND, _read_settings)


@router.put("/api/settings/ev-savings")
async def update_savings_settings(changes: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    """Save the sent inputs; ``null`` makes one unknown again. A refused value saves nothing."""
    try:
        return await run_in(ON_DEMAND, _save_settings, changes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

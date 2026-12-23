"""Contracted power and its trip warning: the Settings › Energy sheet's API.

``GET`` returns the contracted kW (from the tariff, the one source), the trip
curve the warning is computed from, the alert settings and whether Telegram is
set up. ``PUT`` takes any subset of ``contracted_power_kw``, ``enabled``,
``warn_fraction``, ``telegram`` and ``voice``; omitted fields keep their saved
value. The curve and its sources: ``docs/energy/contracted-power.md``.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.energy.billing.tariff import load_tariff, save_contracted_power_kw
from src.energy.meters.contracted_power import (
    ContractedPowerAlertPrefs,
    clamp_warn_fraction,
    load_alert_prefs,
    save_alert_prefs,
    trip_curve_payload,
)
from src.notify_config import is_notify_configured

logger = logging.getLogger(__name__)

router = APIRouter()


class ContractedPowerPayload(BaseModel):
    """A partial update from the Settings sheet."""

    contracted_power_kw: Optional[float] = None
    enabled: Optional[bool] = None
    warn_fraction: Optional[float] = None
    telegram: Optional[bool] = None
    voice: Optional[bool] = None


def _payload() -> Dict[str, Any]:
    tariff = load_tariff()
    return {
        "contracted_power_kw": tariff.contracted_power_kw(),
        "tariff_configured": tariff.configured,
        "curve": trip_curve_payload(),
        "prefs": asdict(load_alert_prefs()),
        "telegram_configured": is_notify_configured(),
    }


@router.get("/api/energy/contracted-power")
async def get_contracted_power() -> Dict[str, Any]:
    """Return the contracted power, the trip curve and the alert settings."""
    return _payload()


@router.put("/api/energy/contracted-power")
async def update_contracted_power(body: ContractedPowerPayload) -> Dict[str, Any]:
    """Save the contracted kW and/or the alert settings; echo the new state."""
    if body.contracted_power_kw is not None:
        try:
            save_contracted_power_kw(body.contracted_power_kw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    alert_fields = ("enabled", "warn_fraction", "telegram", "voice")
    if any(getattr(body, name) is not None for name in alert_fields):
        current = load_alert_prefs()
        try:
            fraction = (
                clamp_warn_fraction(body.warn_fraction)
                if body.warn_fraction is not None
                else current.warn_fraction
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        prefs = ContractedPowerAlertPrefs(
            enabled=current.enabled if body.enabled is None else body.enabled,
            warn_fraction=fraction,
            telegram=current.telegram if body.telegram is None else body.telegram,
            voice=current.voice if body.voice is None else body.voice,
        )
        save_alert_prefs(prefs)
    return _payload()

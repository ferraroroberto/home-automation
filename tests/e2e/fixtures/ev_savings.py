"""EV savings fixtures: synthetic ``/api/tesla/savings`` and ``/api/settings/ev-savings`` bodies."""

from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Any, Dict

from src.devices.car.ev_savings_settings import NUMBERS
from src.savings_model import opportunity_settings


def ev_savings_settings_body() -> Dict[str, Any]:
    """The inputs: some set, the previous car's insurance unknown."""
    inputs: Dict[str, Any] = {name: None for name in ("purchase_date", *NUMBERS)}
    inputs.update({
        "purchase_date": "2020-01-15", "ev_price_eur": 30000.0, "old_value_eur": 5000.0, "old_l_per_100km": 7.0,
        "old_fuel_eur_l": 1.5, "ev_insurance_eur_year": 500.0,
    })
    limits = {name: {"min": low, "max": high} for name, (low, high) in NUMBERS.items()}
    return {"inputs": inputs, "limits": limits, "measured_kwh_per_100km": 16.4, "opportunity": opportunity_settings()}


def _charge(days_ago: int, place: str, **over: Any) -> Dict[str, Any]:
    start = int(time.time()) - days_ago * 86400
    base = {
        "start_ts": start, "end_ts": start + 7200, "place": place, "kwh": 20.0, "cost_eur": 4.0,
        "rate_eur_kwh": 0.2, "grid_kwh": None, "solar_kwh": None, "grid_rate_eur_kwh": None,
        "export_rate_eur_kwh": None, "estimated": False, "month": "2020-02", "km": None, "needs": None,
    }
    return {**base, **over}


def ev_savings_body(free_before_recording: bool = False, opportunity: bool = False) -> Dict[str, Any]:
    """Two months of savings: solar, Supercharger and odometer charges, one category unknown.

    ``free_before_recording`` drops the odometer charge, as the server does when
    that stretch is priced at 0. ``opportunity`` adds the forgone return of a
    chosen rate, which the server leaves out at 0.
    """
    month_ev = {"energy": 40.0, "insurance": 41.0, "maintenance": 8.0, "road_tax": 4.0}
    month_old = {"energy": 105.0, "insurance": None, "maintenance": 25.0, "road_tax": 12.0}
    body: Dict[str, Any] = {
        "configured": True, "currency": "EUR", "since": "2020-01-15", "recorded_since": "2020-02-01",
        "km": 2000.0, "efficiency": {"kwh_per_100km": 16.4, "source": "measured"}, "estimated": True,
        "unpriced_charges": 0, "missing": ["old_insurance_eur_year", "supercharger_bill"], "up_front_eur": 25000.0,
        "unpriced_by_input": {"supercharger_bill": 1}, "partial_charges": 1,
        "supercharger_import": {"state": "scope_missing", "checked_at": int(time.time()), "charges": 0},
        "categories": {
            "energy": {"after": 80.0, "before": 210.0, "saved": 130.0},
            "insurance": {"after": 82.0, "before": None, "saved": None},
            "maintenance": {"after": 16.0, "before": 50.0, "saved": 34.0},
            "road_tax": {"after": 8.0, "before": 24.0, "saved": 16.0},
        },
        "counted": ["energy", "maintenance", "road_tax"],
        "saved_eur": 180.0, "after_eur": 104.0, "before_eur": 284.0,
        "break_even": {"state": "projected", "date": (date.today() + timedelta(days=3650)).isoformat()},
        "months": [{"month": m, "km": 1000.0, "after": dict(month_ev), "before": dict(month_old)} for m in ("2020-01", "2020-02")],
        "charges": [
            _charge(1, "home", cost_eur=2.6, rate_eur_kwh=0.13, grid_kwh=8.0, solar_kwh=12.0,
                    grid_rate_eur_kwh=0.25, export_rate_eur_kwh=0.05),
            _charge(3, "supercharger", kwh=30.0, cost_eur=None, rate_eur_kwh=None, needs="supercharger_bill"),
            _charge(40, "odometer", kwh=164.0, cost_eur=21.3, km=1000.0, rate_eur_kwh=0.13, estimated=True),
        ],
    }
    if free_before_recording:
        body["charges"] = [c for c in body["charges"] if c["place"] != "odometer"]
        body["estimated"] = False
    if opportunity:
        for month in body["months"]:
            month["after"]["opportunity"], month["before"]["opportunity"] = 50.0, 0.0
        body["categories"]["opportunity"] = {"after": 100.0, "before": 0.0, "saved": -100.0}
        body["counted"].append("opportunity")
        body.update(saved_eur=80.0, after_eur=204.0)
    return body

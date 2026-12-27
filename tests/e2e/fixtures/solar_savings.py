"""Solar savings fixtures: synthetic ``/api/energy/solar-savings`` and ``/api/settings/solar-savings`` bodies."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict

from src.energy.solar.savings_settings import NUMBERS, STATUSES
from src.savings_model import opportunity_settings


def solar_savings_settings_body() -> Dict[str, Any]:
    """The inputs: the costs set, one break requested, the rest unknown."""
    inputs: Dict[str, Any] = {name: None for name in (*NUMBERS, *STATUSES)}
    inputs.update({"solar_cost_eur": 8000.0, "heat_pump_cost_eur": 4000.0, "property_tax_status": "requested"})
    limits = {name: {"min": low, "max": high} for name, (low, high) in NUMBERS.items()}
    return {"inputs": inputs, "limits": limits, "opportunity": opportunity_settings()}


def solar_savings_body(expected: bool = False) -> Dict[str, Any]:
    """Two months of savings; ``expected`` counts the requested property-tax bonus."""
    month_after = {"electricity": 30.0, "heating": 0.0}
    month_before = {"electricity": 90.0, "heating": 50.0}
    return {
        "currency": "EUR", "since": "2020-01-15", "panels": 12, "expected": expected,
        "tax_breaks_eur": 1500.0 if expected else 0.0, "pending": [] if expected else ["property_tax"],
        "missing": ["permit_fee_eur", "income_tax_status"], "missing_hours": 3,
        "up_front_eur": 10500.0 if expected else 12000.0,
        "categories": {
            "electricity": {"after": 60.0, "before": 180.0, "saved": 120.0},
            "heating": {"after": 0.0, "before": 100.0, "saved": 100.0},
        },
        "counted": ["electricity", "heating"],
        "saved_eur": 220.0, "after_eur": 60.0, "before_eur": 280.0,
        "break_even": {"state": "projected", "date": (date.today() + timedelta(days=3650)).isoformat()},
        "months": [{"month": m, "after": dict(month_after), "before": dict(month_before)}
                   for m in ("2020-01", "2020-02")],
    }

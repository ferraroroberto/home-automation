"""The owner's inputs for the EV savings view, every one editable in the app.

Kept in gitignored ``config/ev_savings.json`` (committed ``…sample.json`` with
synthetic values), written atomically: the purchase date, and one number for
each name in :data:`NUMBERS`.

An input that was never entered is ``None`` and means *unknown*. Nothing here
fills in a default, so no figure can pass for the owner's own; the one default,
the opportunity rate's, is applied by the model and named where it is chosen.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.local_time import HOME_TZ
from src.runtime_files import CONFIG_DIR
from src.savings_model import OPPORTUNITY_LIMITS

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "ev_savings.json"

#: Lowest and highest accepted value of each number; they only catch typing slips.
NUMBERS: Dict[str, Tuple[float, float]] = {
    "purchase_odometer_km": (0, 1_000_000),
    "ev_price_eur": (0, 1_000_000),
    "incentives_eur": (0, 1_000_000),
    "charger_eur": (0, 1_000_000),
    "ev_kwh_per_100km": (5, 60),
    "ev_insurance_eur_year": (0, 20_000),
    "ev_maintenance_eur_year": (0, 20_000),
    "ev_road_tax_eur_year": (0, 20_000),
    "old_price_eur": (0, 1_000_000),
    # What the old car was sold for.
    "old_value_eur": (0, 1_000_000),
    "old_repair_eur": (0, 1_000_000),
    "old_l_per_100km": (1, 40),
    "old_fuel_eur_l": (0.1, 10),
    "old_insurance_eur_year": (0, 20_000),
    "old_maintenance_eur_year": (0, 20_000),
    "old_road_tax_eur_year": (0, 20_000),
    "other_eur_kwh": (0, 5),
    "estimated_eur_kwh": (0, 5),
    "before_recording_eur_kwh": (0, 5),
    # Empty takes the default return of :mod:`src.savings_model`; 0 leaves it out.
    "opportunity_rate_pct": OPPORTUNITY_LIMITS,
}
# Inputs a saved file may still hold that nothing reads: a Supercharger charge is what was billed.
_RETIRED = frozenset({"supercharger_eur_kwh"})
_FIRST_DAY, _LAST_DAY = date(2000, 1, 1), date(2100, 1, 1)


@dataclass(frozen=True)
class EvSavingsSettings:
    """What the owner entered. A missing key of ``numbers`` is unknown."""

    purchase_date: Optional[date] = None
    numbers: Mapping[str, float] = field(default_factory=dict)

    def number(self, name: str) -> Optional[float]:
        return self.numbers.get(name)

    def to_dict(self) -> Dict[str, Any]:
        """Every input by name, unknown ones as ``None``."""
        return {
            "purchase_date": self.purchase_date.isoformat() if self.purchase_date else None,
            **{name: self.number(name) for name in NUMBERS},
        }


def _number(name: str, value: Any, limits: Tuple[float, float]) -> float:
    low, high = limits
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return float(value)


def _day(name: str, value: Any) -> date:
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a date (YYYY-MM-DD)") from exc
    if not _FIRST_DAY <= day <= _LAST_DAY:
        raise ValueError(f"{name} must be between {_FIRST_DAY.year} and {_LAST_DAY.year}")
    return day


def _in_force(name: str, records: List[Any], today: date) -> Any:
    """The value in force today from a list of ``{"from", "value"}`` records.

    A file saved while an input could hold several dated values still has such
    a list. The first record also covers the days before it.
    """
    if not all(isinstance(record, dict) for record in records):
        raise ValueError(f"{name} records must have a date and a value")
    dated = sorted(((_day(name, r.get("from")), r.get("value")) for r in records), key=lambda item: item[0])
    if not dated:
        return None
    started = [value for since, value in dated if since <= today]
    return started[-1] if started else dated[0][1]


def _apply(settings: EvSavingsSettings, name: str, value: Any) -> EvSavingsSettings:
    """``settings`` with one input replaced; ``None`` makes it unknown again."""
    if name == "purchase_date":
        return EvSavingsSettings(None if value is None else _day(name, value), settings.numbers)
    if name not in NUMBERS:
        raise ValueError(f"unknown input: {name}")
    numbers = {k: v for k, v in settings.numbers.items() if k != name}
    if value is not None:
        numbers[name] = _number(name, value, NUMBERS[name])
    return EvSavingsSettings(settings.purchase_date, numbers)


def load_ev_savings_settings(path: Optional[Path] = None, today: Optional[date] = None) -> EvSavingsSettings:
    """The inputs in force. A stored value that is not valid is ignored, so it reads unknown.

    A stored list of dated values reads as the one in force ``today``.

    Raises :class:`~src._schedule_store.StoreUnreadableError` when the file
    exists but cannot be read.
    """
    raw = read_json(Path(path) if path is not None else DEFAULT_PATH, None)
    settings = EvSavingsSettings()
    for name, value in (raw.items() if isinstance(raw, dict) else ()):
        if name in _RETIRED:
            continue
        try:
            if isinstance(value, list):
                value = _in_force(name, value, today or datetime.now(HOME_TZ).date())
            settings = _apply(settings, name, value)
        except ValueError as exc:
            logger.warning("⚠️ Ignoring a saved EV savings input: %s", exc)
    return settings


def save_ev_savings_settings(changes: Mapping[str, Any], path: Optional[Path] = None) -> EvSavingsSettings:
    """Save ``changes`` over what is stored. One refused value raises and saves nothing."""
    target = Path(path) if path is not None else DEFAULT_PATH
    settings = load_ev_savings_settings(target)
    for name, value in changes.items():
        settings = _apply(settings, name, value)
    if changes:
        write_json_atomic(target, settings.to_dict())
        logger.info("💾 Saved EV savings inputs: %s", ", ".join(sorted(changes)))
    return settings

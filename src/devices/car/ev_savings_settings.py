"""The owner's inputs for the EV savings view, every one editable in the app.

Kept in gitignored ``config/ev_savings.json`` (committed ``…sample.json`` with
synthetic values), written atomically. Two kinds of input:

* :data:`SCALARS`: one number each, plus the purchase date;
* :data:`SERIES`: a price or yearly cost that changes over time, as dated
  records ``{"from": "YYYY-MM-DD", "value": number}``.

An input that was never entered is ``None`` or an empty list and means
*unknown*. Nothing here fills in a default, so no figure can pass for the
owner's own.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "ev_savings.json"

#: Lowest and highest accepted value of each single number; they only catch typing slips.
SCALARS: Dict[str, Tuple[float, float]] = {
    "purchase_odometer_km": (0, 1_000_000),
    "ev_price_eur": (0, 1_000_000),
    "ev_kwh_per_100km": (5, 60),
    "old_price_eur": (0, 1_000_000),
    "old_value_eur": (0, 1_000_000),
    "old_repair_eur": (0, 1_000_000),
    "old_l_per_100km": (1, 40),
    "estimated_eur_kwh": (0, 5),
}
#: Lowest and highest accepted value of each dated input.
SERIES: Dict[str, Tuple[float, float]] = {
    "ev_insurance_eur_year": (0, 20_000),
    "ev_maintenance_eur_year": (0, 20_000),
    "ev_road_tax_eur_year": (0, 20_000),
    "old_fuel_eur_l": (0.1, 10),
    "old_insurance_eur_year": (0, 20_000),
    "old_maintenance_eur_year": (0, 20_000),
    "old_road_tax_eur_year": (0, 20_000),
    "other_eur_kwh": (0, 5),
}
_MAX_RECORDS = 200
# Inputs a saved file may still hold that nothing reads: a Supercharger charge is what was billed.
_RETIRED = frozenset({"supercharger_eur_kwh"})
_FIRST_DAY, _LAST_DAY = date(2000, 1, 1), date(2100, 1, 1)


@dataclass(frozen=True, order=True)
class DatedValue:
    """A value in force from ``since`` until the next record."""

    since: date
    value: float


@dataclass(frozen=True)
class EvSavingsSettings:
    """What the owner entered. A missing key of ``numbers`` or ``series`` is unknown."""

    purchase_date: Optional[date] = None
    numbers: Mapping[str, float] = field(default_factory=dict)
    series: Mapping[str, Tuple[DatedValue, ...]] = field(default_factory=dict)

    def number(self, name: str) -> Optional[float]:
        return self.numbers.get(name)

    def dated(self, name: str) -> Tuple[DatedValue, ...]:
        return self.series.get(name, ())

    def to_dict(self) -> Dict[str, Any]:
        """Every input by name, unknown ones as ``None`` or an empty list."""
        return {
            "purchase_date": self.purchase_date.isoformat() if self.purchase_date else None,
            **{name: self.number(name) for name in SCALARS},
            **{name: [{"from": r.since.isoformat(), "value": r.value} for r in self.dated(name)]
               for name in SERIES},
        }


def value_on(records: Sequence[DatedValue], day: date) -> Optional[float]:
    """The value in force on ``day``; ``None`` with no record at all.

    The first record also covers the days before it: the owner enters the price
    they know, and a day just before it was not free.
    """
    if not records:
        return None
    current = records[0].value
    for record in records:
        if record.since > day:
            break
        current = record.value
    return current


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


def _records(name: str, value: Any) -> List[DatedValue]:
    if not isinstance(value, list) or len(value) > _MAX_RECORDS:
        raise ValueError(f"{name} must be a list of at most {_MAX_RECORDS} records")
    records = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError(f"{name} records must have a date and a value")
        records.append(DatedValue(_day(name, item.get("from")), _number(name, item.get("value"), SERIES[name])))
    if len({r.since for r in records}) != len(records):
        raise ValueError(f"{name} has two records for one date")
    return sorted(records)


def _apply(settings: EvSavingsSettings, name: str, value: Any) -> EvSavingsSettings:
    """``settings`` with one input replaced; ``None`` makes it unknown again."""
    if name == "purchase_date":
        day = None if value is None else _day(name, value)
        return EvSavingsSettings(day, settings.numbers, settings.series)
    if name in SCALARS:
        numbers = {k: v for k, v in settings.numbers.items() if k != name}
        if value is not None:
            numbers[name] = _number(name, value, SCALARS[name])
        return EvSavingsSettings(settings.purchase_date, numbers, settings.series)
    if name in SERIES:
        series = {**settings.series, name: tuple(_records(name, value or []))}
        return EvSavingsSettings(settings.purchase_date, settings.numbers, series)
    raise ValueError(f"unknown input: {name}")


def load_ev_savings_settings(path: Optional[Path] = None) -> EvSavingsSettings:
    """The inputs in force. A stored value that is not valid is ignored, so it reads unknown.

    Raises :class:`~src._schedule_store.StoreUnreadableError` when the file
    exists but cannot be read.
    """
    raw = read_json(Path(path) if path is not None else DEFAULT_PATH, None)
    settings = EvSavingsSettings()
    for name, value in (raw.items() if isinstance(raw, dict) else ()):
        if name in _RETIRED:
            continue
        try:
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

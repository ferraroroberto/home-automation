"""The owner's inputs for the solar savings view, every one editable in the app.

Kept in gitignored ``config/solar_savings.json`` (committed ``…sample.json``
with synthetic values), written atomically: one amount for each name in
:data:`NUMBERS` and one status for each name in :data:`STATUSES`.

An input that was never entered is ``None`` and means *unknown*. The start date
and the panel count are not here: they belong to ``config/pv_system.json``.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.runtime_files import CONFIG_DIR
from src.savings_model import OPPORTUNITY_LIMITS

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "solar_savings.json"

#: Lowest and highest accepted value of each number; they only catch typing slips.
NUMBERS: Dict[str, Tuple[float, float]] = {
    "solar_cost_eur": (0, 1_000_000),
    "heat_pump_cost_eur": (0, 1_000_000),
    "works_tax_eur": (0, 100_000),
    "permit_fee_eur": (0, 100_000),
    "income_tax_eur": (0, 1_000_000),
    "property_tax_eur_year": (0, 100_000),
    "property_tax_years": (1, 50),
    "works_tax_refund_eur": (0, 100_000),
    "gas_eur_year": (0, 100_000),
    # Empty takes the default return of :mod:`src.savings_model`; 0 leaves it out.
    "opportunity_rate_pct": OPPORTUNITY_LIMITS,
}
#: Where a tax break stands.
REQUESTED, GRANTED, RECEIVED, NOT_CLAIMED = "requested", "granted", "received", "not_claimed"
STATUSES = ("income_tax_status", "property_tax_status", "works_tax_refund_status")
_STATUS_VALUES = (REQUESTED, GRANTED, RECEIVED, NOT_CLAIMED)


@dataclass(frozen=True)
class SolarSavingsSettings:
    """What the owner entered. A missing key is unknown."""

    numbers: Mapping[str, float] = field(default_factory=dict)
    statuses: Mapping[str, str] = field(default_factory=dict)

    def number(self, name: str) -> Optional[float]:
        return self.numbers.get(name)

    def status(self, name: str) -> Optional[str]:
        return self.statuses.get(name)

    def to_dict(self) -> Dict[str, Any]:
        """Every input by name, unknown ones as ``None``."""
        return {
            **{name: self.number(name) for name in NUMBERS},
            **{name: self.status(name) for name in STATUSES},
        }


def _apply(settings: SolarSavingsSettings, name: str, value: Any) -> SolarSavingsSettings:
    """``settings`` with one input replaced; ``None`` makes it unknown again."""
    numbers = {k: v for k, v in settings.numbers.items() if k != name}
    statuses = {k: v for k, v in settings.statuses.items() if k != name}
    if name in STATUSES:
        if value is not None:
            if value not in _STATUS_VALUES:
                raise ValueError(f"{name} must be one of {', '.join(_STATUS_VALUES)}")
            statuses[name] = value
    elif name in NUMBERS:
        if value is not None:
            low, high = NUMBERS[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number")
            if not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f"{name} must be between {low:g} and {high:g}")
            numbers[name] = float(value)
    else:
        raise ValueError(f"unknown input: {name}")
    return SolarSavingsSettings(numbers, statuses)


def load_solar_savings_settings(path: Optional[Path] = None) -> SolarSavingsSettings:
    """The stored inputs. A value that is not valid is ignored, so it reads unknown.

    Raises :class:`~src._schedule_store.StoreUnreadableError` when the file
    exists but cannot be read.
    """
    raw = read_json(Path(path) if path is not None else DEFAULT_PATH, None)
    settings = SolarSavingsSettings()
    for name, value in (raw.items() if isinstance(raw, dict) else ()):
        try:
            settings = _apply(settings, name, value)
        except ValueError as exc:
            logger.warning("⚠️ Ignoring a saved solar savings input: %s", exc)
    return settings


def save_solar_savings_settings(changes: Mapping[str, Any], path: Optional[Path] = None) -> SolarSavingsSettings:
    """Save ``changes`` over what is stored. One refused value raises and saves nothing."""
    target = Path(path) if path is not None else DEFAULT_PATH
    settings = load_solar_savings_settings(target)
    for name, value in changes.items():
        settings = _apply(settings, name, value)
    if changes:
        write_json_atomic(target, settings.to_dict())
        logger.info("💾 Saved solar savings inputs: %s", ", ".join(sorted(changes)))
    return settings

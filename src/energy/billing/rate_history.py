"""Dated electricity rates — which prices, taxes and discount applied on a day.

UI-free. ``config/tariff.json``'s top-level fields are the base rates (in force
from the beginning of time); its optional ``rate_history`` list overlays them,
each entry effective from a local date. An entry carries only the fields that
changed: anything it leaves out keeps the value in force before it. Resolving a
day therefore never depends on entries dated after it, so recording a newer
invoice cannot change the estimate for an earlier period.

Fields an entry (or the base) may set::

    periods: {P1: {price_eur_kwh}, ...}  pre-tax, pre-discount energy price
    vat_pct
    electricity_tax_pct                  tax as a % of the discounted subtotal
    electricity_tax_eur_kwh              per-kWh tax, or the floor when a % is set
    fixed: {power_term_p1_eur_kw_year | _eur_kw_day, power_term_p3_..., marketing_margin_...,
            meter_rental_eur_day}
    other_daily_eur                      other per-day charges (e.g. social-discount financing)
    discount: {pct, annual_cap_kwh}      social discount and its yearly kWh cap (0 = no cap)

The contracted power is a property of the supply, not of a rate: it is read
from the base ``fixed.contracted_power_kw`` for every date, and an entry that
sets it is refused, since nothing would price it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Tuple

# An entry's fields are validated against these, so a typo in a hand-edited
# file fails loudly instead of silently pricing with a stale value.
_ENTRY_KEYS = frozenset({
    "effective_from", "source", "periods", "vat_pct", "electricity_tax_pct",
    "electricity_tax_eur_kwh", "fixed", "other_daily_eur", "discount",
})
_FIXED_KEYS = frozenset({
    "power_term_p1_eur_kw_year", "power_term_p3_eur_kw_year", "marketing_margin_eur_kw_year",
    "power_term_p1_eur_kw_day", "power_term_p3_eur_kw_day", "marketing_margin_eur_kw_day",
    "meter_rental_eur_day",
})
_DAYS_PER_YEAR = 365.0


@dataclass(frozen=True)
class Rates:
    """Every price, tax and discount in force from ``effective_from``."""

    effective_from: date
    source: str
    prices: Dict[str, float]
    vat_pct: float
    electricity_tax_pct: float
    electricity_tax_eur_kwh: float
    # P1 power term, P3 power term and marketing margin, each €/kW·day: the
    # invoice prints and rounds them as three lines.
    power_terms_eur_kw_day: Tuple[float, float, float]
    meter_rental_eur_day: float
    other_daily_eur: float
    discount_pct: float
    discount_annual_cap_kwh: float

    def price(self, period_key: str) -> float:
        """Pre-tax, pre-discount energy €/kWh for ``period_key``."""
        return self.prices.get(period_key, 0.0)

    def marginal_all_in(self, period_key: str) -> float:
        """What one more grid kWh in ``period_key`` costs, taxes in, discount out."""
        price = self.price(period_key)
        if self.electricity_tax_pct > 0:
            pre_vat = price * (1.0 + self.electricity_tax_pct / 100.0)
        else:
            pre_vat = price + self.electricity_tax_eur_kwh
        return pre_vat * (1.0 + self.vat_pct / 100.0)


def _number(value: Any, where: str, low: float = 0.0, high: float = 1e6) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where} must be a number") from exc
    if not low <= number <= high:
        raise ValueError(f"{where} must be between {low:g} and {high:g}")
    return number


def _validate_entry(entry: Dict[str, Any], where: str) -> None:
    unknown = set(entry) - _ENTRY_KEYS
    if unknown:
        raise ValueError(f"{where} has unknown field(s): {', '.join(sorted(unknown))}")
    fixed = entry.get("fixed")
    if fixed is not None:
        if not isinstance(fixed, dict):
            raise ValueError(f"{where}.fixed must be an object")
        if "contracted_power_kw" in fixed:
            raise ValueError(
                f"{where}.fixed.contracted_power_kw is not dated: the contracted power is set "
                "once, at the top level of the tariff, for every date")
        unknown_fixed = set(fixed) - _FIXED_KEYS
        if unknown_fixed:
            raise ValueError(f"{where}.fixed has unknown field(s): {', '.join(sorted(unknown_fixed))}")
    for key in ("periods", "discount"):
        if entry.get(key) is not None and not isinstance(entry[key], dict):
            raise ValueError(f"{where}.{key} must be an object")


def _merge(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
    """Overlay ``entry`` on ``state``: nested objects merge field by field."""
    for key, value in entry.items():
        if key in ("effective_from",):
            continue
        if key in ("periods", "fixed", "discount") and isinstance(value, dict):
            merged = dict(state.get(key) or {})
            if key == "fixed":
                _drop_superseded_units(merged, value)
            for sub_key, sub_value in value.items():
                if key == "periods" and isinstance(sub_value, dict) and isinstance(merged.get(sub_key), dict):
                    merged[sub_key] = {**merged[sub_key], **sub_value}
                else:
                    merged[sub_key] = sub_value
            state[key] = merged
        else:
            state[key] = value


def _drop_superseded_units(inherited: Dict[str, Any], entry_fixed: Dict[str, Any]) -> None:
    """Forget an inherited power-term unit that ``entry_fixed`` re-states in the other unit.

    ``_per_kw_day`` prefers the per-day field, so an older per-day value would
    otherwise outrank a newer per-year one. An entry that sets both units of a
    term keeps both: it is self-contained and resolves per day.
    """
    for suffix, other in (("_eur_kw_day", "_eur_kw_year"), ("_eur_kw_year", "_eur_kw_day")):
        for field in entry_fixed:
            if field.endswith(suffix):
                sibling = field[: -len(suffix)] + other
                if sibling not in entry_fixed:
                    inherited.pop(sibling, None)


def _per_kw_day(fixed: Dict[str, Any], name: str, where: str) -> float:
    """A power-term price per kW per day, from its per-day or per-year field."""
    day_key, year_key = f"{name}_eur_kw_day", f"{name}_eur_kw_year"
    if fixed.get(day_key) is not None:
        return _number(fixed[day_key], f"{where}.fixed.{day_key}")
    return _number(fixed.get(year_key, 0.0) or 0.0, f"{where}.fixed.{year_key}") / _DAYS_PER_YEAR


def _resolve(state: Dict[str, Any], effective_from: date, where: str) -> Rates:
    periods = state.get("periods") or {}
    prices = {}
    for key, spec in periods.items():
        raw_price = spec.get("price_eur_kwh", 0.0) if isinstance(spec, dict) else spec
        prices[str(key)] = _number(raw_price, f"{where}.periods.{key}.price_eur_kwh", high=10.0)
    fixed = state.get("fixed") or {}
    discount = state.get("discount") or {}
    power = (
        _per_kw_day(fixed, "power_term_p1", where),
        _per_kw_day(fixed, "power_term_p3", where),
        _per_kw_day(fixed, "marketing_margin", where),
    )
    return Rates(
        effective_from=effective_from,
        source=str(state.get("source") or "tariff"),
        prices=prices,
        vat_pct=_number(state.get("vat_pct", 0.0), f"{where}.vat_pct", high=100.0),
        electricity_tax_pct=_number(
            state.get("electricity_tax_pct", 0.0) or 0.0, f"{where}.electricity_tax_pct", high=100.0),
        electricity_tax_eur_kwh=_number(
            state.get("electricity_tax_eur_kwh", 0.0) or 0.0, f"{where}.electricity_tax_eur_kwh", high=10.0),
        power_terms_eur_kw_day=power,
        meter_rental_eur_day=_number(
            fixed.get("meter_rental_eur_day", 0.0) or 0.0, f"{where}.fixed.meter_rental_eur_day", high=100.0),
        other_daily_eur=_number(state.get("other_daily_eur", 0.0) or 0.0, f"{where}.other_daily_eur", high=100.0),
        discount_pct=_number(discount.get("pct", 0.0) or 0.0, f"{where}.discount.pct", high=100.0),
        discount_annual_cap_kwh=_number(
            discount.get("annual_cap_kwh", 0.0) or 0.0, f"{where}.discount.annual_cap_kwh"),
    )


def parse_rate_history(raw: Dict[str, Any]) -> List[Rates]:
    """Resolve the base rates plus every dated entry, oldest first.

    Raises ``ValueError`` on a malformed entry; the caller decides how loudly
    to degrade.
    """
    base = {key: raw[key] for key in _ENTRY_KEYS if key in raw and key != "effective_from"}
    state: Dict[str, Any] = {}
    _merge(state, base)
    history = [_resolve(state, date.min, "tariff")]

    entries = raw.get("rate_history") or []
    if not isinstance(entries, list):
        raise ValueError("rate_history must be a list")
    dated = []
    seen = set()
    for index, entry in enumerate(entries):
        where = f"rate_history[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be an object")
        _validate_entry(entry, where)
        try:
            effective_from = date.fromisoformat(str(entry["effective_from"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{where}.effective_from must be YYYY-MM-DD") from exc
        if effective_from in seen:
            raise ValueError(f"rate_history has duplicate date {effective_from.isoformat()}")
        seen.add(effective_from)
        dated.append((effective_from, where, entry))
    for effective_from, where, entry in sorted(dated, key=lambda item: item[0]):
        state.pop("source", None)  # a source names one entry, it is not inherited
        _merge(state, entry)
        history.append(_resolve(state, effective_from, where))
    return history


def rates_on(history: List[Rates], day: date) -> Rates:
    """The rates in force on local ``day``: the latest entry dated on or before it."""
    for rates in reversed(history):
        if rates.effective_from <= day:
            return rates
    return history[0]


def upsert_entry(raw: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    """Add or replace the ``rate_history`` entry dated ``entry['effective_from']``.

    Validates the whole history after the change, so a bad entry is never
    written. Returns ``raw`` (mutated) for the caller to persist.
    """
    entries = [e for e in (raw.get("rate_history") or [])
               if not (isinstance(e, dict) and e.get("effective_from") == entry.get("effective_from"))]
    entries.append(entry)
    entries.sort(key=lambda e: str(e.get("effective_from", "")))
    raw["rate_history"] = entries
    parse_rate_history(raw)
    return raw

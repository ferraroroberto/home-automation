"""Electricity bill arithmetic, in the order a Spanish PVPC invoice applies it.

Pure: it prices usage that the caller has already netted hour by hour and split
at every rate change (:mod:`src.energy.billing.billing` does that from the history).
One :class:`Usage` is one stretch of the bill under one set of
:class:`~src.energy.billing.rate_history.Rates`; each stretch is priced line by line
and every line is rounded to the cent, as the invoice does, before the lines
are summed.

Invoice order, per stretch:

1. **Power** — contracted kW × each power term (P1, P3, marketing margin)
   €/kW·day × days, three lines rounded separately.
2. **Energy** — net imported kWh × each period's pre-tax price.
3. **Discount** — ``discount_pct`` of (power + other daily charges), plus
   ``discount_pct`` of the energy line's share that falls within the cap. The
   cap is the annual kWh cap prorated by the stretch's days, plus any cap a
   previous period left unused (``discount_carry_kwh``).
4. **Surplus compensation** — net exported kWh × the export rate, capped at the
   energy line.
5. **Other daily charges** — e.g. the social-discount financing, per day.
6. **Electricity tax** — ``electricity_tax_pct`` of (power + energy − discount
   − compensation + other), never less than ``electricity_tax_eur_kwh`` × net
   imported kWh; with no percentage set the per-kWh figure is the whole tax.
7. **Meter rental** — per day.
8. **One-off charges** — e.g. a distributor's meter visit; outside the
   electricity tax, inside VAT. Only a billed period knows them.
9. **VAT** — ``vat_pct`` of everything above.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List

from src.energy.billing.rate_history import Rates

_DAYS_PER_YEAR = 365.0

LINE_ORDER = (
    "power", "energy", "discount", "compensation", "other",
    "electricity_tax", "meter_rental", "one_off", "vat",
)
# Lines stored as positive amounts that the invoice subtracts.
_DEDUCTIONS = ("discount", "compensation")


@dataclass
class Usage:
    """Net hourly usage for one stretch of a bill under one set of rates."""

    rates: Rates
    days: float
    import_kwh_by_period: Dict[str, float] = field(default_factory=dict)
    export_kwh: float = 0.0
    export_value_eur: float = 0.0  # export kWh already priced hour by hour
    discount_carry_kwh: float = 0.0
    one_off_eur: float = 0.0

    @property
    def import_kwh(self) -> float:
        return sum(self.import_kwh_by_period.values())

    @property
    def discount_cap_kwh(self) -> float:
        """The kWh this stretch may discount: its share of the annual cap plus any carry."""
        share = self.rates.discount_annual_cap_kwh * max(0.0, self.days) / _DAYS_PER_YEAR
        return share + self.discount_carry_kwh


def cents(value: float) -> float:
    """Round half-up to the cent, the way invoice lines are rounded."""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def price_usage(usage: Usage, contracted_power_kw: float) -> Dict[str, float]:
    """Price one stretch: the invoice lines, each rounded to the cent."""
    r = usage.rates
    days = max(0.0, usage.days)
    import_kwh = usage.import_kwh

    power = sum(cents(contracted_power_kw * term * days) for term in r.power_terms_eur_kw_day)
    energy = cents(sum(kwh * r.price(key) for key, kwh in usage.import_kwh_by_period.items()))
    other = cents(r.other_daily_eur * days)

    discount = 0.0
    if r.discount_pct > 0:
        share = 1.0
        if r.discount_annual_cap_kwh > 0 and import_kwh > 0:
            share = min(1.0, usage.discount_cap_kwh / import_kwh)
        discount = (cents((power + other) * r.discount_pct / 100.0)
                    + cents(energy * share * r.discount_pct / 100.0))
    compensation = cents(min(usage.export_value_eur, energy))

    taxable = power + energy - discount - compensation + other
    if r.electricity_tax_pct > 0:
        electricity_tax = cents(max(taxable * r.electricity_tax_pct / 100.0,
                                    import_kwh * r.electricity_tax_eur_kwh))
    else:
        electricity_tax = cents(import_kwh * r.electricity_tax_eur_kwh)
    meter_rental = cents(r.meter_rental_eur_day * days)
    one_off = cents(usage.one_off_eur)
    vat = cents((taxable + electricity_tax + meter_rental + one_off) * r.vat_pct / 100.0)
    return {
        "power": cents(power),
        "energy": energy,
        "discount": cents(discount),
        "compensation": compensation,
        "other": other,
        "electricity_tax": electricity_tax,
        "meter_rental": meter_rental,
        "one_off": one_off,
        "vat": vat,
    }


def line_total(lines: Dict[str, float]) -> float:
    """The bill total from its lines: compensation and discount are deductions."""
    charges = sum(lines[k] for k in LINE_ORDER if k not in _DEDUCTIONS)
    return cents(charges - sum(lines[k] for k in _DEDUCTIONS))


def price_bill(stretches: List[Usage], contracted_power_kw: float) -> Dict[str, Any]:
    """Price every stretch of a window and sum them into one bill.

    Returns the summed ``lines``, the ``total``, the kWh it rests on, and how
    much of the window's discount cap that import used.
    """
    lines = {key: 0.0 for key in LINE_ORDER}
    cap_kwh = 0.0
    capped = False
    for usage in stretches:
        stretch_lines = price_usage(usage, contracted_power_kw)
        for key in LINE_ORDER:
            lines[key] += stretch_lines[key]
        if usage.rates.discount_pct > 0 and usage.rates.discount_annual_cap_kwh > 0:
            capped = True
            cap_kwh += usage.discount_cap_kwh
    lines = {key: cents(value) for key, value in lines.items()}
    import_kwh = sum(u.import_kwh for u in stretches)
    return {
        "lines": lines,
        "total": line_total(lines),
        "days": round(sum(max(0.0, u.days) for u in stretches), 2),
        "import_kwh": round(import_kwh, 3),
        "export_kwh": round(sum(u.export_kwh for u in stretches), 3),
        "discount_cap_kwh": round(cap_kwh, 3) if capped else None,
        "discount_cap_used_pct": round(100.0 * import_kwh / cap_kwh, 1) if capped and cap_kwh > 0 else None,
    }

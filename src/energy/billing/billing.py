"""Bill estimates from the energy history: any window, and each billing period.

UI-free. Splits a window's hourly buckets at every rate change, nets import
against export hour by hour (as the meter does), prices each stretch with
:mod:`src.energy.billing.bill`, and reports how many hours of the window had no
monitoring at all.

**Missing is not zero.** An hour with no samples is counted in
``missing_hours``, never priced as an hour of zero use. A *measured* estimate
prices only the hours it has; a *filled* one scales each stretch's energy up to
the hours it spans (missing and, for a running period, still to come) and is
labelled an estimate.

**Savings are differences of bills.** Self-consumption savings are the bill
with every consumed kWh bought from the grid minus the bill with solar but no
export credit; export credit is that minus the real bill. The discount cap and
the percentage taxes are therefore counted the way the invoice counts them.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.energy.billing.bill import Usage, price_bill
from src.energy.billing.tariff import Tariff, period_for, rate_for
from src.energy.invoice_ledger import billed_days, invoice_age

_HOUR = 3600

# How a bill is built from the same hours: as metered, as if no panels existed
# (every consumed kWh imported, nothing exported), or with solar but no export credit.
ACTUAL, NO_SOLAR, NO_EXPORT = "actual", "no_solar", "no_export"


def _hour_floor(ts: float) -> int:
    return int(ts) - int(ts) % _HOUR


def _slots(start: datetime, end: datetime) -> List[int]:
    """Every hour start in ``[start, end)``, as epoch seconds."""
    first = _hour_floor(start.timestamp())
    if first < start.timestamp():
        first += _HOUR
    return list(range(first, int(end.timestamp()), _HOUR))


def _stretches(tariff: Tariff, start: datetime, end: datetime) -> List[Tuple[datetime, datetime]]:
    """``[start, end)`` cut at every rate change inside it."""
    cuts = [start]
    for rates in tariff.rate_history:
        boundary = datetime.combine(rates.effective_from, datetime.min.time()) \
            if rates.effective_from.year > 1 else None
        if boundary is not None and start < boundary < end:
            cuts.append(boundary)
    cuts.append(end)
    return list(zip(cuts[:-1], cuts[1:]))


def window_bill(
    buckets: List[Dict[str, Any]],
    tariff: Tariff,
    start: datetime,
    end: datetime,
    now: Optional[datetime] = None,
    mode: str = ACTUAL,
    fill: bool = False,
    discount_carry_kwh: float = 0.0,
    one_off_eur: float = 0.0,
) -> Dict[str, Any]:
    """Price the local window ``[start, end)`` as one bill.

    ``fill`` scales each stretch's metered energy to every hour it spans; the
    hours not yet reached (``end`` after ``now``) count as to come, not missing.
    ``discount_carry_kwh`` is discount cap a previous period left unused, and
    ``one_off_eur`` a charge the invoice states that no meter reading explains.
    """
    now = now or datetime.now()
    by_hour = {_hour_floor(float(b["hour_start"])): b for b in buckets}
    usages: List[Usage] = []
    expected = covered = 0
    for seg_start, seg_end in _stretches(tariff, start, end):
        rates = tariff.rates_on(seg_start.date())
        usage = Usage(rates=rates, days=(seg_end - seg_start).total_seconds() / 86_400.0)
        slots = _slots(seg_start, seg_end)
        past = [s for s in slots if s < now.timestamp()]
        seen = [s for s in past if s in by_hour]
        expected += len(past)
        covered += len(seen)
        for slot in seen:
            _add_hour(usage, by_hour[slot], tariff, mode)
        if fill and seen and len(slots) > len(seen):
            _scale(usage, len(slots) / len(seen))
        usages.append(usage)
    usages[0].discount_carry_kwh = discount_carry_kwh
    usages[-1].one_off_eur = one_off_eur
    result = price_bill(usages, _contracted_kw(tariff))
    result.update({
        "expected_hours": expected,
        "covered_hours": covered,
        "missing_hours": expected - covered,
        "filled": fill,
    })
    return result


def _add_hour(usage: Usage, bucket: Dict[str, Any], tariff: Tariff, mode: str) -> None:
    dt = datetime.fromtimestamp(int(bucket["hour_start"]))
    house = (bucket.get("house_wh") or 0.0) / 1000.0
    imported = (bucket.get("import_wh") or 0.0) / 1000.0
    exported = (bucket.get("export_wh") or 0.0) / 1000.0
    if mode == NO_SOLAR:
        net_import, net_export = house, 0.0
    else:
        net_import = max(0.0, imported - exported)
        net_export = 0.0 if mode == NO_EXPORT else max(0.0, exported - imported)
    key = period_for(dt, tariff)
    usage.import_kwh_by_period[key] = usage.import_kwh_by_period.get(key, 0.0) + net_import
    usage.export_kwh += net_export
    usage.export_value_eur += net_export * rate_for(dt, tariff)


def _scale(usage: Usage, factor: float) -> None:
    usage.import_kwh_by_period = {k: v * factor for k, v in usage.import_kwh_by_period.items()}
    usage.export_kwh *= factor
    usage.export_value_eur *= factor


def _contracted_kw(tariff: Tariff) -> float:
    return tariff.contracted_power_kw() or 0.0


def window_summary(
    buckets: List[Dict[str, Any]],
    tariff: Tariff,
    start: datetime,
    end: datetime,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """The Money view's summary for a window: the bill, and what solar saved on it."""
    actual = window_bill(buckets, tariff, start, end, now)
    no_solar = window_bill(buckets, tariff, start, end, now, mode=NO_SOLAR)
    no_export = window_bill(buckets, tariff, start, end, now, mode=NO_EXPORT)
    lines = actual["lines"]
    return {
        "estimated_bill": actual["total"],
        "cost_without_solar": no_solar["total"],
        "savings": round(no_solar["total"] - no_export["total"], 2),
        "export_credit": round(no_export["total"] - actual["total"], 2),
        "total_solar_benefit": round(no_solar["total"] - actual["total"], 2),
        "fixed_cost": round(lines["power"] + lines["other"] + lines["meter_rental"], 2),
        "lines": lines,
        "days": actual["days"],
        "discount_cap_kwh": actual["discount_cap_kwh"],
        "discount_cap_used_pct": actual["discount_cap_used_pct"],
        "missing_hours": actual["missing_hours"],
        "expected_hours": actual["expected_hours"],
    }


def invoice_window(invoice: Dict[str, Any]) -> Tuple[datetime, datetime]:
    """The local hours an invoice bills, from its first billed day's midnight."""
    first, after_last = billed_days(invoice)
    return (datetime.combine(first, datetime.min.time()),
            datetime.combine(after_last, datetime.min.time()))


def _cap_kwh(invoice: Dict[str, Any], tariff: Tariff) -> float:
    start, end = invoice_window(invoice)
    rates = tariff.rates_on(start.date())
    if rates.discount_pct <= 0:
        return 0.0
    return rates.discount_annual_cap_kwh * (end - start).days / 365.0


def discount_carries(invoices: List[Dict[str, Any]], tariff: Tariff) -> Dict[str, float]:
    """Unused discount cap each invoice inherits, keyed by invoice id, plus ``"next"``.

    A period that bills less than its cap passes the difference on to the next
    one; the chain restarts wherever the ledger has a gap between invoices.
    """
    carries: Dict[str, float] = {}
    carry = 0.0
    previous: Optional[Dict[str, Any]] = None
    for invoice in sorted(invoices, key=lambda inv: inv["period_start"]):
        if previous is not None and previous["period_end"] != invoice["period_start"]:
            carry = 0.0
        carries[invoice["id"]] = carry
        carry = max(0.0, _cap_kwh(invoice, tariff) + carry - invoice["billed_kwh"])
        previous = invoice
    carries["next"] = carry
    return carries


def _billed_comparison(invoice: Dict[str, Any], tariff: Tariff, buckets: List[Dict[str, Any]],
                       now: datetime, carry: float) -> Dict[str, Any]:
    start, end = invoice_window(invoice)
    extras = {"discount_carry_kwh": carry, "one_off_eur": invoice.get("one_off_eur", 0.0)}
    measured = window_bill(buckets, tariff, start, end, now, **extras)
    filled = window_bill(buckets, tariff, start, end, now, fill=True, **extras)
    billed = invoice["total_eur"]
    return {
        "id": invoice["id"],
        "period_start": invoice["period_start"],
        "period_end": invoice["period_end"],
        "billed_total": billed,
        "billed_kwh": invoice["billed_kwh"],
        "estimate": measured["total"],
        "estimate_filled": filled["total"],
        "estimate_kwh": measured["import_kwh"],
        "diff_pct": round(100.0 * (filled["total"] - billed) / billed, 1) if billed else None,
        "missing_hours": measured["missing_hours"],
        "expected_hours": measured["expected_hours"],
        "discount_cap_used_pct": measured["discount_cap_used_pct"],
    }


def billing_periods(
    tariff: Tariff,
    invoices: List[Dict[str, Any]],
    hourly_between: Callable[[int, int], List[Dict[str, Any]]],
    now: Optional[datetime] = None,
    compare: int = 3,
) -> Dict[str, Any]:
    """The running billing period and the last ``compare`` billed ones.

    The running period starts the day the newest invoice ends and runs as long
    as that invoice did; it is priced at the rates in force (the newest
    invoice's, being an unbilled period) and is always an estimate.
    """
    now = now or datetime.now()
    if not invoices:
        return {"prices_from": None, "current": None, "billed": []}
    ordered = sorted(invoices, key=lambda inv: inv["period_end"])
    newest = ordered[-1]
    recent = ordered[-compare:] if compare > 0 else []
    first = min(invoice_window(inv)[0] for inv in recent + [newest])
    buckets = hourly_between(int(first.timestamp()), int(now.timestamp()) + _HOUR)
    carries = discount_carries(invoices, tariff)

    billed = [_billed_comparison(inv, tariff, buckets, now, carries[inv["id"]]) for inv in recent]
    billed.reverse()

    last_start, start = invoice_window(newest)
    end = max(start + (start - last_start), now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
    current: Optional[Dict[str, Any]] = None
    if start < now:
        so_far = window_bill(buckets, tariff, start, now, now, discount_carry_kwh=carries["next"])
        projected = window_bill(buckets, tariff, start, end, now, fill=True,
                                discount_carry_kwh=carries["next"])
        current = {
            "period_start": (start - timedelta(days=1)).date().isoformat(),
            "period_end": (end - timedelta(days=1)).date().isoformat(),
            "so_far": so_far["total"],
            "projected": projected["total"],
            "lines": projected["lines"],
            "import_kwh_so_far": so_far["import_kwh"],
            "discount_cap_kwh": projected["discount_cap_kwh"],
            "discount_cap_used_pct": projected["discount_cap_used_pct"],
            "missing_hours": so_far["missing_hours"],
            "expected_hours": so_far["expected_hours"],
            "estimate": True,
        }
    return {
        "prices_from": {
            "id": newest["id"],
            "period_start": newest["period_start"],
            "period_end": newest["period_end"],
            "issued": newest.get("issued"),
            **invoice_age(newest, now.date()),
        },
        "current": current,
        "billed": billed,
    }

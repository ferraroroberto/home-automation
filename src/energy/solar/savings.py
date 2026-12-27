"""Whether the solar panels and the heat pump pay off, as one investment.

Two categories are compared from the day the array went live
(``config/pv_system.json`` ``installed_on``):

* **electricity** — each month's bill as metered against the same month with no
  solar, both from :func:`src.energy.billing.billing.window_summary`, so the
  surplus is credited as billed.
* **heating** — the gas the heat pump replaced, at the owner's yearly baseline,
  against nothing: the heat pump's electricity is inside the electricity bills
  and is not taken off the gas.

The return the money paid up front would have earned, the totals and the
break-even are worked out in :mod:`src.savings_model`. Tax breaks reduce the
money paid up front: only granted or received ones, unless the expected case
is asked for, which adds the requested ones.

:func:`build` is pure. :func:`load` reads the stores and calls it.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

from src.energy.billing.billing import window_summary
from src.energy.billing.tariff import Tariff, load_tariff
from src.energy.meters import energy_history
from src.energy.solar.pv_system_config import load_pv_system_config
from src.energy.solar.savings_settings import (
    GRANTED,
    NOT_CLAIMED,
    RECEIVED,
    REQUESTED,
    SolarSavingsSettings,
    load_solar_savings_settings,
)
from src.local_time import HOME_TZ
from src.savings_model import (
    DEFAULT_OPPORTUNITY_PCT,
    days_by_month,
    rounded,
    summarize,
    yearly_cost,
)

CATEGORIES = ("electricity", "heating")

#: Each tax break: its status input and the amounts that multiply into its worth.
_BREAKS: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    ("income_tax", "income_tax_status", ("income_tax_eur",)),
    ("property_tax", "property_tax_status", ("property_tax_eur_year", "property_tax_years")),
    ("works_tax_refund", "works_tax_refund_status", ("works_tax_refund_eur",)),
)


def _break_amount(settings: SolarSavingsSettings, names: Sequence[str]) -> Optional[float]:
    total = 1.0
    for name in names:
        value = settings.number(name)
        if value is None:
            return None
        total *= value
    return total


def _tax_breaks(settings: SolarSavingsSettings, expected: bool) -> Tuple[Optional[float], List[str], List[str]]:
    """The breaks counted, the requested ones left out, and the unknown inputs.

    Nothing counted while a break is unknown is ``None``, not zero.
    """
    counted_statuses = {GRANTED, RECEIVED, REQUESTED} if expected else {GRANTED, RECEIVED}
    total, pending, missing = 0.0, [], []
    unknown = False
    for key, status_name, amounts in _BREAKS:
        status = settings.status(status_name)
        if status is None:
            missing.append(status_name)
            unknown = True
            continue
        if status == NOT_CLAIMED:
            continue
        missing += [name for name in amounts if settings.number(name) is None]
        if status not in counted_statuses:
            pending.append(key)
            continue
        amount = _break_amount(settings, amounts)
        unknown = unknown or amount is None
        total += amount or 0.0
    return (None if unknown and not total else total), pending, missing


def _up_front(settings: SolarSavingsSettings, breaks: float) -> Optional[float]:
    """The money the package took, less the tax breaks counted.

    Both main costs must be known. An unknown works tax or permit fee adds
    nothing and is named in ``missing``.
    """
    solar, heat_pump = settings.number("solar_cost_eur"), settings.number("heat_pump_cost_eur")
    if solar is None or heat_pump is None:
        return None
    return solar + heat_pump + sum(settings.number(n) or 0.0 for n in ("works_tax_eur", "permit_fee_eur")) - breaks


def _monthly(settings: SolarSavingsSettings, buckets: Sequence[Dict[str, Any]], tariff: Tariff,
             since: date, now: datetime) -> Tuple[List[Dict[str, Any]], int]:
    """Each month's cost of both sides, ``None`` where unknown, and the hours with no monitoring."""
    months, missing_hours = [], 0
    for month, days in days_by_month(since, now.date()).items():
        start = datetime.combine(days[0], datetime.min.time())
        end = min(datetime.combine(days[-1] + timedelta(days=1), datetime.min.time()), now)
        inside = [b for b in buckets if start.timestamp() <= b["hour_start"] < end.timestamp()]
        after: Dict[str, Optional[float]] = {"electricity": None}
        before: Dict[str, Optional[float]] = {"electricity": None}
        if tariff.configured:
            bill = window_summary(inside, tariff, start, end, now)
            missing_hours += bill["missing_hours"]
            # A month with no monitored hour is unknown, never a month without use;
            # its first hour has had no time to be recorded yet.
            if bill["expected_hours"] <= 1 or bill["expected_hours"] > bill["missing_hours"]:
                after["electricity"] = bill["estimated_bill"]
                before["electricity"] = bill["cost_without_solar"]
        gas = yearly_cost(settings.number("gas_eur_year"), days)
        after["heating"] = None if gas is None else 0.0
        before["heating"] = gas
        months.append({"month": month, "after": after, "before": before})
    return months, missing_hours


def build(settings: SolarSavingsSettings, buckets: Sequence[Dict[str, Any]], tariff: Tariff,
          since: Optional[date], panels: Optional[int], now: datetime, expected: bool = False) -> Dict[str, Any]:
    """The savings view: totals, months and what is unknown (pure). ``now`` is local and naive."""
    breaks, pending, break_gaps = _tax_breaks(settings, expected)
    started = since is not None and since <= now.date()
    months, missing_hours = _monthly(settings, buckets, tariff, since, now) if started else ([], 0)
    missing = [name for name in ("solar_cost_eur", "heat_pump_cost_eur", "works_tax_eur", "permit_fee_eur",
                                 "gas_eur_year") if settings.number(name) is None]
    missing += break_gaps
    if since is None:
        missing.append("installed_on")
    if not tariff.configured:
        missing.append("tariff")
    elif any(month["before"]["electricity"] is None for month in months):
        missing.append("energy_history")
    rate = settings.number("opportunity_rate_pct")
    summary = summarize(months, CATEGORIES, "electricity", _up_front(settings, breaks or 0.0),
                        DEFAULT_OPPORTUNITY_PCT if rate is None else rate,
                        since if started else None, now.date())
    return rounded({
        "currency": tariff.currency,
        "since": since.isoformat() if since else None,
        "panels": panels,
        "expected": expected,
        "tax_breaks_eur": breaks,
        "pending": pending,
        "missing": missing,
        "missing_hours": missing_hours,
        **summary,
    })


def load(expected: bool = False, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The savings view from the solar configuration, the energy history, the tariff and the inputs."""
    now = now or datetime.now(HOME_TZ).replace(tzinfo=None)
    system = load_pv_system_config()
    since = system.installed_on if system else None
    buckets = []
    if since is not None and since <= now.date():
        first = datetime.combine(since, datetime.min.time())
        buckets = energy_history.hourly_between(int(first.timestamp()), int(now.timestamp()) + 3600)
    return build(load_solar_savings_settings(), buckets, load_tariff(), since,
                 system.panels if system else None, now, expected)

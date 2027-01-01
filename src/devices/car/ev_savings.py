"""Whether the EV pays off: its real running cost against the car it replaced.

Follows the car app's own model (charging cost by place, against what a fuel
car would have cost for the same distance) and adds this household's tariff,
its own solar and the fixed costs of owning each car. The comparison with the
car app's figures is in ``docs/energy/ev-savings.md``.

Four categories are compared from the purchase day on: energy, insurance,
maintenance and road tax. The return the extra money up front would have
earned is a fifth, worked out with the totals and the break-even in
:mod:`src.savings_model`. A category counts only when both cars' figures are
known; otherwise it is left out on both sides and named in ``missing``, so an
unknown never passes for zero. Energy must be known for there to be a total.
While some charges have no price and others do, energy is the priced ones' sum,
marked partial by ``partial_charges``: a lower bound on the cost, never the total.

The kilometres driven before recording began come from the odometer. Their
charging is an estimate (distance times efficiency, at the average price of a
home charge) and is marked so. The owner can price that stretch instead; at 0
it has no charging row and its distance still counts.

A Supercharger charge is what the account was billed. Each stored bill is one
charge, in place of whatever the car recorded for the same stop, and the billed
energy of the unrecorded stretch comes off its odometer estimate.

:func:`build` is pure. :func:`load` reads the stores and calls it.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.devices.car import supercharger_history, tesla_history
from src.devices.car.charge_costs import (
    ChargePlace,
    CounterPoint,
    MeterHours,
    PricedCharge,
    price_bill,
    price_charge,
)
from src.devices.car.ev_savings_settings import (
    EvSavingsSettings,
    load_ev_savings_settings,
)
from src.devices.car.tesla_client import BilledSession
from src.devices.car.tesla_settings import load_tesla_settings
from src.energy.billing.tariff import Tariff, load_tariff
from src.energy.meters import energy_history
from src.local_time import HOME_TZ
from src.savings_model import (
    DEFAULT_OPPORTUNITY_PCT,
    BreakEvenState,
    add,
    days_by_month,
    month_of,
    rounded,
    summarize,
    yearly_cost,
)

_HOUR = 3600
#: Less distance than this gives an efficiency that is mostly battery-% rounding.
_MIN_EFFICIENCY_KM = 50.0
#: How late the sampler can notice a charge, for matching a car-flagged Supercharger session to its bill.
_BILL_MATCH_S = 30 * 60

#: Fixed cost categories; each has an ``ev_…`` and an ``old_…`` yearly input.
FIXED_CATEGORIES = ("insurance", "maintenance", "road_tax")
CATEGORIES = ("energy", *FIXED_CATEGORIES)


@dataclass(frozen=True)
class Records:
    """What the stores hold: merged charges, drives and the first odometer read."""

    charges: Sequence[Mapping[str, Any]] = ()
    drives: Sequence[Mapping[str, Any]] = ()
    #: ``(ts, km)`` of the first stored read with an odometer.
    first_odometer: Optional[Tuple[int, float]] = None
    #: Counter readings of each charge, by its start.
    points: Mapping[int, Sequence[CounterPoint]] = field(default_factory=dict)
    #: Billed Supercharger sessions, and the outcome of their last import.
    bills: Sequence[BilledSession] = ()
    bill_import: Optional[supercharger_history.ImportStatus] = None


@dataclass(frozen=True)
class _Gap:
    """The distance driven between the purchase and the first recorded read."""

    first: date
    last: date
    km: float

    def days(self) -> List[date]:
        return [self.first + timedelta(days=i) for i in range((self.last - self.first).days + 1)]

    @property
    def km_per_day(self) -> float:
        return self.km / len(self.days())


def _day_of(ts: int) -> date:
    return datetime.fromtimestamp(ts, HOME_TZ).date()


def _efficiency(settings: EvSavingsSettings, drives: Iterable[Mapping[str, Any]]) -> Tuple[Optional[float], str]:
    """kWh per 100 km and where it comes from: the owner's figure, else the recorded drives."""
    entered = settings.number("ev_kwh_per_100km")
    if entered is not None:
        return entered, "entered"
    measured = [(d["km"], d["energy_kwh"]) for d in drives if d["energy_kwh"] is not None]
    km = sum(k for k, _ in measured)
    if km < _MIN_EFFICIENCY_KM:
        return None, "unknown"
    return sum(e for _, e in measured) / km * 100, "measured"


def _gap(settings: EvSavingsSettings, first: Optional[Tuple[int, float]]) -> Optional[_Gap]:
    """The unrecorded stretch, or ``None`` when there is none or it cannot be measured."""
    odometer = settings.number("purchase_odometer_km")
    if settings.purchase_date is None or odometer is None or first is None:
        return None
    last = _day_of(first[0])
    if last < settings.purchase_date or first[1] <= odometer:
        return None
    return _Gap(settings.purchase_date, last, first[1] - odometer)


def _average_home_rate(charges: Iterable[PricedCharge]) -> Optional[float]:
    priced = [c for c in charges if c.place is ChargePlace.HOME and c.cost_eur is not None and c.kwh]
    kwh = sum(c.kwh or 0.0 for c in priced)
    return sum(c.cost_eur or 0.0 for c in priced) / kwh if kwh > 0 else None


def _with_estimates(charges: Sequence[PricedCharge], rate: Optional[float]) -> List[PricedCharge]:
    """Charges at an unknown place take the estimated rate, marked so."""
    return [
        PricedCharge(**{**c.__dict__, "rate_eur_kwh": rate, "cost_eur": c.kwh * rate, "estimated": True})
        if c.place is ChargePlace.UNKNOWN and c.kwh is not None and rate is not None else c
        for c in charges
    ]


def _same_stop(bill: BilledSession, charge: Mapping[str, Any]) -> bool:
    """Whether a recorded away charge is the billed one: the car cannot be in two at once."""
    if charge["location"] == "home":
        return False
    margin = _BILL_MATCH_S if charge.get("supercharger") else 0
    return charge["start_ts"] <= bill.end_ts + margin and charge["end_ts"] >= bill.start_ts - margin


def _billed(records: Records, since: Optional[date],
            currency: str) -> Tuple[List[PricedCharge], List[Mapping[str, Any]]]:
    """The billed charges, and the recorded ones no bill stands for, both from ``since`` on."""
    left = list(records.charges)
    priced = []
    for bill in records.bills:
        same = [charge for charge in left if _same_stop(bill, charge)]
        left = [charge for charge in left if charge not in same]
        energies = [charge["kwh_added"] for charge in same if charge["kwh_added"] is not None]
        if since is None or _day_of(bill.start_ts) >= since:
            priced.append(price_bill(bill, sum(energies) if energies else None, currency))
    return priced, [c for c in left if since is None or _day_of(c["start_ts"]) >= since]


def _gap_rows(gap: Optional[_Gap], efficiency: Optional[float], rate: Optional[float],
              billed_kwh: float = 0.0) -> List[Dict[str, Any]]:
    """One estimated charging row per month of the gap, less the energy billed within it."""
    km_by_month: Dict[str, float] = {}
    first_day: Dict[str, date] = {}
    for day in gap.days() if gap else []:
        km_by_month[month_of(day)] = km_by_month.get(month_of(day), 0.0) + (gap.km_per_day if gap else 0.0)
        first_day.setdefault(month_of(day), day)
    rows = []
    total_kwh = gap.km * efficiency / 100 if gap and efficiency is not None else 0.0
    unbilled = max(0.0, total_kwh - billed_kwh) / total_kwh if total_kwh > 0 else 1.0
    for month, km in km_by_month.items():
        kwh = km * efficiency / 100 * unbilled if efficiency is not None else None
        start = first_day[month]
        rows.append({
            "start_ts": int(datetime(start.year, start.month, start.day, tzinfo=HOME_TZ).timestamp()),
            "month": month, "place": "odometer", "km": km, "kwh": kwh, "rate_eur_kwh": rate,
            "cost_eur": kwh * rate if kwh is not None and rate is not None else None, "estimated": True,
        })
    return rows


def _km_by_day(drives: Iterable[Mapping[str, Any]], gap: Optional[_Gap], since: date) -> Dict[date, float]:
    km: Dict[date, float] = {day: gap.km_per_day for day in gap.days()} if gap else {}
    for drive in drives:
        day = _day_of(drive["start_ts"])
        if day >= since:
            km[day] = km.get(day, 0.0) + (drive["km"] or 0.0)
    return km


def _fuel_cost(settings: EvSavingsSettings, km_by_day: Mapping[date, float], days: Iterable[date]) -> Optional[float]:
    """What the old car would have burned over the same distance."""
    litres, price = settings.number("old_l_per_100km"), settings.number("old_fuel_eur_l")
    if litres is None or price is None:
        return None
    return sum(km_by_day.get(day, 0.0) for day in days) * litres / 100 * price


def _in_energy_total(row: Mapping[str, Any]) -> bool:
    """Whether the energy total waits for this row's cost.

    A charge with no energy figure at all is listed, never priced; ``unpriced_charges``
    counts it. A Supercharger charge is money paid, so its cost is waited for regardless.
    """
    return row["kwh"] is not None or row["cost_eur"] is not None or row["place"] in ("odometer", "supercharger")


def _needs(row: Mapping[str, Any], efficiency: Optional[float], foreign_bill: bool) -> Optional[str]:
    """The input that would price this row, or ``None`` when nothing is waited for."""
    if row["cost_eur"] is not None or not _in_energy_total(row):
        return None
    if row["place"] == "supercharger":
        return "supercharger_currency" if foreign_bill else "supercharger_bill"
    if row["place"] == "odometer" and efficiency is None:
        return "ev_kwh_per_100km"
    return {"home": "tariff", "other": "other_eur_kwh"}.get(row["place"], "estimated_eur_kwh")


def _monthly(settings: EvSavingsSettings, rows: Sequence[Mapping[str, Any]], km_by_day: Mapping[date, float],
             since: date, today: date, partial: bool) -> List[Dict[str, Any]]:
    """Each month's cost of both cars by category, ``None`` where it is unknown.

    With ``partial``, energy adds up the priced rows and a month that leaves one out says so.
    """
    months = []
    for month, days in days_by_month(since, today).items():
        ev_energy: Optional[float] = 0.0
        left_out = False
        for row in rows:
            if row["month"] != month or not _in_energy_total(row):
                continue
            if partial and row["cost_eur"] is None:
                left_out = True
            else:
                ev_energy = add(ev_energy, row["cost_eur"])
        ev: Dict[str, Optional[float]] = {"energy": ev_energy}
        old: Dict[str, Optional[float]] = {"energy": _fuel_cost(settings, km_by_day, days)}
        for name in FIXED_CATEGORIES:
            ev[name] = yearly_cost(settings.number(f"ev_{name}_eur_year"), days)
            old[name] = yearly_cost(settings.number(f"old_{name}_eur_year"), days)
        months.append({"month": month, "km": sum(km_by_day.get(day, 0.0) for day in days), "after": ev, "before": old,
                       "partial": left_out})
    return months


def _missing(settings: EvSavingsSettings, unpriced: Mapping[str, int], gap_known: bool,
             foreign_bill: bool) -> List[str]:
    """The inputs whose absence leaves something out, by name."""
    missing = [name for name in (
        "ev_price_eur", "incentives_eur", "charger_eur", "old_value_eur", "old_repair_eur",
        "old_l_per_100km", "old_fuel_eur_l",
        *(f"{car}_{kind}_eur_year" for kind in FIXED_CATEGORIES for car in ("ev", "old")),
    ) if settings.number(name) is None]
    if settings.purchase_date is None:
        missing.append("purchase_date")
    if not gap_known:
        missing.append("purchase_odometer_km")
    missing += [name for name in ("other_eur_kwh", "tariff") if name in unpriced]
    if foreign_bill:
        missing.append("supercharger_currency")
    elif "supercharger_bill" in unpriced:
        missing.append("supercharger_bill")
    missing += [name for name in ("estimated_eur_kwh", "ev_kwh_per_100km") if name in unpriced]
    return missing


def _up_front(settings: EvSavingsSettings) -> Optional[float]:
    """The extra money the switch took: the EV after incentives and its charger, less what the old car gave back.

    The old car gave back its sale price and the repair it no longer needed.
    The two prices must be known. An unknown incentive, charger or repair adds
    nothing and is named in ``missing``.
    """
    price, sale = settings.number("ev_price_eur"), settings.number("old_value_eur")
    if price is None or sale is None:
        return None
    incentives, charger, repair = (settings.number(name) or 0.0
                                   for name in ("incentives_eur", "charger_eur", "old_repair_eur"))
    return price - incentives + charger - sale - repair


def build(settings: EvSavingsSettings, records: Records, meter: MeterHours, tariff: Tariff,
          usable_kwh: float, today: date) -> Dict[str, Any]:
    """The savings view: totals, months and every charge, newest first (pure)."""
    since = settings.purchase_date
    billed, charges = _billed(records, since, tariff.currency)
    priced = billed + [price_charge(c, records.points.get(c["start_ts"], ()), meter, tariff, settings, usable_kwh)
                       for c in charges]
    entered = settings.number("estimated_eur_kwh")
    rate = entered if entered is not None else _average_home_rate(priced)
    efficiency, source = _efficiency(settings, records.drives)
    gap = _gap(settings, records.first_odometer)
    rows = [{**c.to_dict(), "place": c.place.value, "month": month_of(_day_of(c.start_ts)), "km": None}
            for c in _with_estimates(priced, rate)]
    first_read = records.first_odometer[0] if records.first_odometer else 0
    before = settings.number("before_recording_eur_kwh")
    # Free charging is a known zero: no row, so neither its energy nor its price is asked for.
    if before != 0:
        billed_before = sum(c.kwh or 0.0 for c in billed if c.start_ts < first_read)
        rows += _gap_rows(gap, efficiency, rate if before is None else before, billed_before)
    foreign_bill = any(
        b.cost and b.currency != tariff.currency and (since is None or _day_of(b.start_ts) >= since)
        for b in records.bills
    )
    gap_known = settings.number("purchase_odometer_km") is not None
    km_by_day = _km_by_day(records.drives, gap, since) if since else {}
    for row in rows:
        row["needs"] = _needs(row, efficiency, foreign_bill)
    unpriced = Counter(row["needs"] for row in rows if row["needs"])
    # A partial sum needs something priced to add up; with nothing priced the total stays unknown.
    priced_any = any(row["cost_eur"] is not None for row in rows)
    partial_charges = sum(unpriced.values()) if priced_any else 0
    months = (_monthly(settings, rows, km_by_day, since, today, bool(partial_charges))
              if since and since <= today else [])
    opportunity_pct = settings.number("opportunity_rate_pct")
    if opportunity_pct is None:
        opportunity_pct = DEFAULT_OPPORTUNITY_PCT
    totals = summarize(months, CATEGORIES, "energy", _up_front(settings), opportunity_pct, since, today)
    if partial_charges and totals["break_even"]["state"] == BreakEvenState.REACHED.value:
        # The saving is only an upper bound, so it cannot show the money as covered.
        totals["break_even"] = {"state": BreakEvenState.UNKNOWN.value, "date": None}
    return rounded({
        "currency": tariff.currency,
        "since": since.isoformat() if since else None,
        "recorded_since": _day_of(records.first_odometer[0]).isoformat() if records.first_odometer else None,
        "km": sum(km_by_day.values()) if since else None,
        "efficiency": {"kwh_per_100km": efficiency, "source": source},
        "estimated": any(row["estimated"] for row in rows),
        "unpriced_charges": sum(1 for row in rows if row["kwh"] is None and row["cost_eur"] is None
                                and row["place"] not in ("odometer", "supercharger")),
        "missing": _missing(settings, unpriced, gap_known, foreign_bill),
        "unpriced_by_input": dict(unpriced),
        "partial_charges": partial_charges,
        "supercharger_import": asdict(records.bill_import) if records.bill_import else None,
        **totals,
        "charges": sorted(rows, key=lambda row: row["start_ts"], reverse=True),
    })


def _read_points(conn: sqlite3.Connection, charge: Mapping[str, Any]) -> List[CounterPoint]:
    """The counter readings of one charge: the charger's own, else the car's."""
    span = (charge["start_ts"], charge["end_ts"])
    if charge["source"] == "charger":
        rows = conn.execute(
            "SELECT ts, session_kwh AS kwh FROM charger_readings WHERE ts BETWEEN ? AND ? ORDER BY ts", span,
        ).fetchall()
        if rows:
            return [(r["ts"], r["kwh"]) for r in rows]
    rows = conn.execute(
        "SELECT ts, charge_energy_added_kwh AS kwh FROM samples WHERE ts BETWEEN ? AND ?"
        " AND charging_state IN ('Charging', 'Starting', 'Complete', 'Stopped')"
        " AND charge_energy_added_kwh IS NOT NULL ORDER BY ts", span,
    ).fetchall()
    return [(r["ts"], r["kwh"]) for r in rows]


def read_records(path: Optional[Path] = None) -> Records:
    """The car store's charges, drives and first odometer read."""
    with tesla_history.connect_store(path) as conn:
        charges = tesla_history.merge_charging(conn.execute("SELECT * FROM charging_sessions").fetchall())
        drives = [dict(r) for r in conn.execute("SELECT start_ts, km, energy_kwh FROM drives").fetchall()]
        first = conn.execute(
            "SELECT ts, odometer_km FROM samples WHERE odometer_km IS NOT NULL ORDER BY ts LIMIT 1").fetchone()
        points = {c["start_ts"]: _read_points(conn, c) for c in charges if c["location"] == "home"}
    return Records(charges, drives, (first["ts"], first["odometer_km"]) if first else None, points,
                   supercharger_history.load_bills(path), supercharger_history.load_status(path))


def _meter_hours(charges: Sequence[Mapping[str, Any]]) -> MeterHours:
    home = [c for c in charges if c["location"] == "home"]
    if not home:
        return MeterHours({})
    first = min(c["start_ts"] for c in home)
    after = max(c["end_ts"] for c in home) + _HOUR
    return MeterHours.from_buckets(energy_history.hourly_between(first - first % _HOUR, after))


def load(today: Optional[date] = None) -> Dict[str, Any]:
    """The savings view from the stores, the tariff and the owner's inputs."""
    records = read_records()
    return build(load_ev_savings_settings(), records, _meter_hours(records.charges), load_tariff(),
                 load_tesla_settings().usable_kwh, today or datetime.now(HOME_TZ).date())


def measured_efficiency() -> Optional[float]:
    """kWh per 100 km of the recorded drives, for the settings page's default."""
    value, _ = _efficiency(EvSavingsSettings(), read_records().drives)
    return None if value is None else round(value, 1)

"""What each charge cost: where it happened, its energy, its rate and its price.

A home charge is priced hour by hour, the way the electricity bill nets the
meter (:mod:`src.energy.billing.billing`): in each hour the car's energy comes
from the grid up to the hour's net import, and the rest is own solar that would
otherwise have been exported. Grid energy costs the all-in rate of the hour's
tariff period; own solar costs the export rate, the money given up by not
selling it.

A Supercharger charge is priced only from what the Tesla account was billed
(:func:`price_bill`); one with no bill stored has no cost.

An hour with no meter reading is priced as grid energy and marks the charge
``estimated``. A price nobody entered leaves the cost ``None``, never zero.

Pure: the readings, the tariff and the prices all come in as arguments.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from src.devices.car.ev_savings_settings import EvSavingsSettings, value_on
from src.devices.car.tesla_client import BilledSession
from src.energy.billing.tariff import Tariff, period_for, rate_for
from src.local_time import HOME_TZ

_HOUR = 3600

#: A session counter reading: when, and the kWh delivered so far.
CounterPoint = Tuple[int, float]


class ChargePlace(str, Enum):
    """Where a charge happened, as far as the readings can tell."""

    HOME = "home"
    SUPERCHARGER = "supercharger"
    OTHER = "other"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class PricedCharge:
    """One charge with its price. ``None`` is unknown."""

    start_ts: int
    end_ts: int
    place: ChargePlace
    kwh: Optional[float]
    cost_eur: Optional[float]
    rate_eur_kwh: Optional[float]
    grid_kwh: Optional[float] = None
    solar_kwh: Optional[float] = None
    grid_rate_eur_kwh: Optional[float] = None
    export_rate_eur_kwh: Optional[float] = None
    estimated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class MeterHours:
    """Each hour's net import (kWh) still unclaimed by a charge."""

    net_import_kwh: Dict[int, float]

    @classmethod
    def from_buckets(cls, buckets: Sequence[Mapping[str, Any]]) -> "MeterHours":
        return cls({
            int(b["hour_start"]): max(0.0, (b["import_wh"] - (b.get("export_wh") or 0.0)) / 1000.0)
            for b in buckets if b.get("import_wh") is not None
        })

    def take(self, hour: int, kwh: float) -> Optional[float]:
        """The part of ``kwh`` the grid supplied in ``hour``; ``None`` with no reading."""
        net = self.net_import_kwh.get(hour)
        if net is None:
            return None
        grid = min(kwh, net)
        self.net_import_kwh[hour] = net - grid
        return grid


def place_of(charge: Mapping[str, Any]) -> ChargePlace:
    """The place of a stored charging session."""
    if charge["location"] == "home":
        return ChargePlace.HOME
    if charge.get("supercharger"):
        return ChargePlace.SUPERCHARGER
    return ChargePlace.OTHER if charge["location"] == "away" else ChargePlace.UNKNOWN


def _spread(into: Dict[int, float], start: int, end: int, kwh: float) -> None:
    """Add ``kwh`` evenly over ``start`` to ``end``, hour by hour."""
    if end <= start:
        hour = start - start % _HOUR
        into[hour] = into.get(hour, 0.0) + kwh
        return
    at = start
    while at < end:
        hour = at - at % _HOUR
        until = min(end, hour + _HOUR)
        into[hour] = into.get(hour, 0.0) + kwh * (until - at) / (end - start)
        at = until


def energy_by_hour(start: int, end: int, kwh: float, points: Sequence[CounterPoint]) -> Dict[int, float]:
    """A charge's ``kwh`` split over its clock hours.

    The session counter readings give the shape, so a pause takes no energy;
    with none the charge counts as steady. The hours always add up to ``kwh``.
    """
    hours: Dict[int, float] = {}
    at, counter = start, 0.0
    for ts, reading in sorted(points):
        if start <= ts <= end and reading > counter:
            _spread(hours, at, ts, reading - counter)
            counter = reading
        # The counter not moving is a pause: the next energy came after this reading.
        at = max(at, min(ts, end))
    if counter <= 0:
        hours = {}
        _spread(hours, start, end, kwh)
        return hours
    return {hour: part * kwh / counter for hour, part in hours.items()}


def _export_rate(when: datetime, tariff: Tariff) -> Optional[float]:
    """The export rate at ``when``, or ``None`` before the first one on record."""
    if not any(rate.effective_from <= when.date() for rate in tariff.export_rates):
        return None
    return rate_for(when, tariff)


def _price_home(charge: Mapping[str, Any], kwh: float, points: Sequence[CounterPoint],
                meter: MeterHours, tariff: Tariff) -> PricedCharge:
    grid = solar = grid_cost = solar_cost = 0.0
    estimated = False
    solar_priced = True
    for hour, energy in sorted(energy_by_hour(charge["start_ts"], charge["end_ts"], kwh, points).items()):
        when = datetime.fromtimestamp(hour, HOME_TZ)
        from_grid = meter.take(hour, energy)
        if from_grid is None:
            from_grid, estimated = energy, True
        grid += from_grid
        grid_cost += from_grid * tariff.marginal_all_in(period_for(when, tariff), when.date())
        own = energy - from_grid
        if own > 0:
            rate = _export_rate(when, tariff)
            solar += own
            solar_cost += own * (rate or 0.0)
            solar_priced = solar_priced and rate is not None
    known = tariff.configured and solar_priced
    cost = grid_cost + solar_cost if known else None
    return PricedCharge(
        start_ts=charge["start_ts"], end_ts=charge["end_ts"], place=ChargePlace.HOME, kwh=kwh,
        cost_eur=cost, rate_eur_kwh=cost / kwh if cost is not None and kwh > 0 else None,
        grid_kwh=grid, solar_kwh=solar,
        grid_rate_eur_kwh=grid_cost / grid if grid > 0 and tariff.configured else None,
        export_rate_eur_kwh=solar_cost / solar if solar > 0 and solar_priced else None,
        estimated=estimated,
    )


def price_charge(charge: Mapping[str, Any], points: Sequence[CounterPoint], meter: MeterHours,
                 tariff: Tariff, settings: EvSavingsSettings, usable_kwh: float) -> PricedCharge:
    """Price one stored charging session.

    A session with no energy figure takes it from the battery % at each end,
    marked ``estimated``; with neither, its energy and cost stay unknown.
    """
    kwh, estimated = charge["kwh_added"], False
    if kwh is None and charge["start_pct"] is not None and charge["end_pct"] is not None:
        kwh = max(0.0, charge["end_pct"] - charge["start_pct"]) / 100.0 * usable_kwh
        estimated = True
    place = place_of(charge)
    if kwh is not None and place is ChargePlace.HOME:
        priced = _price_home(charge, kwh, points, meter, tariff)
        return PricedCharge(**{**priced.__dict__, "estimated": priced.estimated or estimated})
    day = datetime.fromtimestamp(charge["start_ts"], HOME_TZ).date()
    rate = None
    if place is ChargePlace.OTHER:
        rate = value_on(settings.dated("other_eur_kwh"), day)
    cost = kwh * rate if kwh is not None and rate is not None else None
    return PricedCharge(start_ts=charge["start_ts"], end_ts=charge["end_ts"], place=place, kwh=kwh,
                        cost_eur=cost, rate_eur_kwh=rate, estimated=estimated)


def price_bill(bill: BilledSession, recorded_kwh: Optional[float], currency: str) -> PricedCharge:
    """A billed Supercharger session. A bill in another currency is not converted: unknown."""
    kwh = bill.kwh if bill.kwh is not None else recorded_kwh
    cost = bill.cost if bill.cost == 0 or bill.currency == currency else None
    return PricedCharge(
        start_ts=bill.start_ts, end_ts=bill.end_ts, place=ChargePlace.SUPERCHARGER, kwh=kwh,
        cost_eur=cost, rate_eur_kwh=cost / kwh if cost is not None and kwh else None,
    )

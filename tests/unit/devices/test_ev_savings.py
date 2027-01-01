"""EV savings: priced charges, the odometer estimate, totals and the break-even date.

Every price, distance and date is synthetic.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.devices.car import ev_savings, tesla_history
from src.devices.car.charge_costs import (
    ChargePlace,
    MeterHours,
    energy_by_hour,
    price_charge,
)
from src.devices.car.charger_client import ChargerReading, ChargeState
from src.devices.car.charger_sessions import SessionTracker, record_reading
from src.devices.car.ev_savings_settings import (
    EvSavingsSettings,
    load_ev_savings_settings,
    save_ev_savings_settings,
)
from src.devices.car.tesla_client import BilledSession
from src.energy.billing.rate_history import parse_rate_history
from src.energy.billing.tariff import ExportRate, Period, Tariff
from src.local_time import HOME_TZ
from src.savings_model import DEFAULT_OPPORTUNITY_PCT

_BOUGHT = date(2020, 1, 1)
_NIGHT = int(datetime(2020, 2, 3, 6, tzinfo=HOME_TZ).timestamp())  # a Monday; P3 until 08:00, then P2


def _tariff(export: bool = True, configured: bool = True) -> Tariff:
    prices = {"P1": 0.4, "P2": 0.3, "P3": 0.1}
    return Tariff(
        currency="EUR", name="Synthetic", calendar="2.0TD",
        rate_history=parse_rate_history({"periods": {k: {"price_eur_kwh": v} for k, v in prices.items()}}),
        export_rates=[ExportRate(date(2020, 1, 1), 0.05)] if export else [],
        periods={k: Period(k, k) for k in prices}, period_order=sorted(prices), holidays=frozenset(),
        fixed={}, configured=configured,
    )


def _charge(start: int, hours: float, kwh: float | None, location: str = "home", **over: Any) -> Dict[str, Any]:
    return {"start_ts": start, "end_ts": start + int(hours * 3600), "kwh_added": kwh, "start_pct": None,
            "end_pct": None, "location": location, "source": "charger", "supercharger": None, **over}


def _bucket(hour: int, import_kwh: float, export_kwh: float = 0.0) -> Dict[str, Any]:
    return {"hour_start": hour, "import_wh": import_kwh * 1000, "export_wh": export_kwh * 1000}


def _price(charge: Dict[str, Any], meter: MeterHours, tariff: Tariff | None = None, points=(),
           settings: EvSavingsSettings = EvSavingsSettings()):
    return price_charge(charge, points, meter, tariff or _tariff(), settings, 60.0)


def test_each_hour_of_a_home_charge_takes_its_own_period_rate() -> None:
    meter = MeterHours.from_buckets([_bucket(_NIGHT + 3600, 9.0), _bucket(_NIGHT + 7200, 9.0)])
    priced = _price(_charge(_NIGHT + 3600, 2, 8.0), meter)  # 07:00-09:00: P3, then P2
    assert priced.cost_eur == pytest.approx(4 * 0.1 + 4 * 0.3)
    assert (priced.grid_kwh, priced.solar_kwh, priced.estimated) == (pytest.approx(8.0), pytest.approx(0.0), False)


def test_energy_beyond_the_net_import_is_own_solar_at_the_export_rate() -> None:
    # The hour imported 3 and exported 1, so the grid gave the car 2 of its 5 kWh.
    meter = MeterHours.from_buckets([_bucket(_NIGHT, 3.0, 1.0)])
    priced = _price(_charge(_NIGHT, 1, 5.0), meter)
    assert (priced.grid_kwh, priced.solar_kwh) == (pytest.approx(2.0), pytest.approx(3.0))
    assert priced.cost_eur == pytest.approx(2 * 0.1 + 3 * 0.05)
    assert priced.export_rate_eur_kwh == pytest.approx(0.05)


def test_two_charges_in_one_hour_do_not_share_the_same_import() -> None:
    meter = MeterHours.from_buckets([_bucket(_NIGHT, 3.0)])
    first = _price(_charge(_NIGHT, 0.5, 2.0), meter)
    second = _price(_charge(_NIGHT + 1800, 0.5, 2.0), meter)
    assert (first.grid_kwh, second.grid_kwh) == (pytest.approx(2.0), pytest.approx(1.0))


def test_an_hour_with_no_meter_reading_is_estimated_as_grid() -> None:
    priced = _price(_charge(_NIGHT, 1, 5.0), MeterHours({}))
    assert priced.estimated and priced.cost_eur == pytest.approx(0.5)


@pytest.mark.parametrize("tariff", [_tariff(export=False), _tariff(configured=False)])
def test_a_missing_rate_leaves_the_cost_unknown(tariff: Tariff) -> None:
    priced = _price(_charge(_NIGHT, 1, 5.0), MeterHours({_NIGHT: 0.0}), tariff)
    assert priced.cost_eur is None and priced.rate_eur_kwh is None


def test_the_counter_readings_place_the_energy_and_a_pause_takes_none() -> None:
    start, end = _NIGHT, _NIGHT + 3 * 3600
    points = [(start + 3600, 4.0), (start + 7200, 4.0), (end, 5.0)]
    assert energy_by_hour(start, end, 10.0, points) == pytest.approx({
        start: 8.0, start + 7200: 2.0})
    assert sum(energy_by_hour(start + 600, end - 700, 7.0, ()).values()) == pytest.approx(7.0)


def test_a_charge_away_takes_the_owner_price_or_stays_unknown() -> None:
    settings = EvSavingsSettings(numbers={"other_eur_kwh": 0.5})
    fast = _price(_charge(_NIGHT, 1, 10.0, "away", supercharger=1), MeterHours({}), settings=settings)
    other = _price(_charge(_NIGHT, 1, 10.0, "away", supercharger=0), MeterHours({}), settings=settings)
    # A Supercharger charge is never priced from an input: only its bill says what it cost.
    assert (fast.place, fast.cost_eur) == (ChargePlace.SUPERCHARGER, None)
    assert (other.place, other.cost_eur) == (ChargePlace.OTHER, pytest.approx(5.0))


def test_a_charge_with_no_counter_takes_its_energy_from_the_battery() -> None:
    charge = _charge(_NIGHT, 1, None, start_pct=20.0, end_pct=30.0)
    priced = _price(charge, MeterHours({_NIGHT: 9.0}))
    assert priced.kwh == pytest.approx(6.0) and priced.estimated


def _noon(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, 12, tzinfo=HOME_TZ).timestamp())


_FULL = EvSavingsSettings(
    purchase_date=_BOUGHT,
    numbers={"purchase_odometer_km": 10.0, "ev_price_eur": 20_000.0, "incentives_eur": 0.0, "charger_eur": 0.0,
             "old_value_eur": 4_000.0, "old_repair_eur": 1_000.0, "old_l_per_100km": 10.0,
             "ev_kwh_per_100km": 20.0, "old_fuel_eur_l": 1.0,
             "ev_insurance_eur_year": 365.25, "old_insurance_eur_year": 730.5,
             "ev_maintenance_eur_year": 0.0, "old_maintenance_eur_year": 365.25,
             "ev_road_tax_eur_year": 0.0, "old_road_tax_eur_year": 365.25,
             # Off here, so each figure below is the running costs alone.
             "opportunity_rate_pct": 0.0},
)
#: 1,000 km before recording began on day 10, then 100 km and one 10 kWh grid charge.
_RECORDS = ev_savings.Records(
    charges=[_charge(_noon(date(2020, 1, 15)), 1, 10.0)],
    drives=[{"start_ts": _noon(date(2020, 1, 14)), "km": 100.0, "energy_kwh": 15.0}],
    first_odometer=(_noon(date(2020, 1, 10)), 1010.0),
)
_TODAY = date(2020, 1, 20)


def _with(**numbers: float | None) -> EvSavingsSettings:
    """The full inputs with some replaced; ``None`` makes one unknown."""
    merged = {**_FULL.numbers, **numbers}
    return EvSavingsSettings(_BOUGHT, {k: v for k, v in merged.items() if v is not None})


def _build(settings: EvSavingsSettings = _FULL, records: ev_savings.Records = _RECORDS) -> Dict[str, Any]:
    meter = MeterHours({_noon(date(2020, 1, 15)): 50.0})
    return ev_savings.build(settings, records, meter, _tariff(), 60.0, _TODAY)


def test_totals_months_and_break_even() -> None:
    out = _build()
    # Noon on a Wednesday is P1 (0.4): the charge cost 4, and the 200 kWh of the gap 80 at that average.
    assert out["categories"]["energy"] == pytest.approx({"after": 84.0, "before": 110.0, "saved": 26.0})
    # Twenty days: insurance saves 1 a day, maintenance and road tax 1 each.
    assert out["saved_eur"] == pytest.approx(26 + 20 * 3)
    assert out["up_front_eur"] == pytest.approx(15_000)
    days_left = round((15_000 - 86) / (86 / 20))
    assert out["break_even"] == {"state": "projected", "date": (_TODAY + timedelta(days=days_left)).isoformat()}
    assert out["missing"] == [] and out["km"] == pytest.approx(1100)
    [charge, gap] = out["charges"]
    assert (charge["place"], charge["estimated"]) == ("home", False)
    assert (gap["place"], gap["estimated"], gap["kwh"], gap["km"]) == ("odometer", True, 200.0, 1000.0)


def test_a_rate_adds_the_forgone_return_and_moves_the_break_even() -> None:
    off = _build()
    out = _build(_with(opportunity_rate_pct=2.0))
    forgone = 15_000 * (1.02 ** (20 / 365.25) - 1)
    assert "opportunity" not in off["categories"]
    assert out["categories"]["opportunity"] == pytest.approx({"after": forgone, "before": 0.0, "saved": -forgone},
                                                             abs=1e-3)
    assert out["saved_eur"] == pytest.approx(off["saved_eur"] - forgone, abs=1e-3)
    assert sum(m["after"]["opportunity"] for m in out["months"]) == pytest.approx(forgone, abs=1e-3)
    assert out["break_even"]["date"] > off["break_even"]["date"]


def test_no_chosen_rate_takes_the_default() -> None:
    chosen = _build(_with(opportunity_rate_pct=DEFAULT_OPPORTUNITY_PCT))
    assert _build(_with(opportunity_rate_pct=None)) == chosen and "opportunity" in chosen["counted"]


def test_an_unknown_price_leaves_the_opportunity_cost_unknown() -> None:
    out = _build(_with(opportunity_rate_pct=10.0, ev_price_eur=None))
    assert out["categories"]["opportunity"]["saved"] is None and "opportunity" not in out["counted"]
    assert out["saved_eur"] is not None and out["missing"] == ["ev_price_eur"]


def test_changing_an_input_changes_the_savings_and_the_date() -> None:
    before, after = _build(), _build(_with(old_fuel_eur_l=2.0))
    assert after["saved_eur"] == pytest.approx(before["saved_eur"] + 110)
    assert after["break_even"]["date"] < before["break_even"]["date"]


def test_the_whole_purchase_moves_the_break_even() -> None:
    before = _build()
    # 20,000 less 3,000 of incentives, plus a 1,500 charger, less the 6,000 sale and the 1,000 repair.
    out = _build(_with(incentives_eur=3_000.0, charger_eur=1_500.0, old_value_eur=6_000.0))
    assert out["up_front_eur"] == pytest.approx(11_500)
    assert out["saved_eur"] == before["saved_eur"]  # the purchase is not a running cost
    days_left = round((11_500 - 86) / (86 / 20))
    assert out["break_even"] == {"state": "projected", "date": (_TODAY + timedelta(days=days_left)).isoformat()}


@pytest.mark.parametrize(("name", "change"), [("incentives_eur", -500), ("charger_eur", 500), ("old_value_eur", -500)])
def test_each_purchase_term_counts_in_its_own_direction(name: str, change: float) -> None:
    out = _build(_with(**{name: _FULL.numbers[name] + 500.0}))
    assert out["up_front_eur"] == pytest.approx(15_000 + change)


@pytest.mark.parametrize("name", ["incentives_eur", "charger_eur"])
def test_an_unknown_incentive_or_charger_is_named(name: str) -> None:
    out = _build(_with(**{name: None}))
    assert out["missing"] == [name] and out["up_front_eur"] == pytest.approx(15_000)


def test_an_unknown_fixed_cost_leaves_its_category_out_for_both_cars() -> None:
    out = _build(_with(old_insurance_eur_year=None))
    assert out["categories"]["insurance"] == {"after": 20.0, "before": None, "saved": None}
    assert out["missing"] == ["old_insurance_eur_year"] and "insurance" not in out["counted"]
    assert out["saved_eur"] == pytest.approx(26 + 20 * 2)


@pytest.mark.parametrize("name", ["old_l_per_100km", "ev_price_eur"])
def test_a_missing_number_makes_the_break_even_unknown(name: str) -> None:
    out = _build(_with(**{name: None}))
    assert out["break_even"] == {"state": "unknown", "date": None}
    assert name in out["missing"]
    assert (out["saved_eur"] is None) == (name == "old_l_per_100km")


def _adding(*charges: Dict[str, Any]) -> ev_savings.Records:
    return ev_savings.Records([*_RECORDS.charges, *charges], _RECORDS.drives, _RECORDS.first_odometer)


def test_an_unpriced_charge_leaves_a_partial_sum_never_free() -> None:
    aways = [_charge(_noon(date(2020, 1, day)), 1, 30.0, "away", supercharger=0) for day in (16, 17)]
    out = _build(records=_adding(*aways))
    # The priced 84 stands as a lower bound, and says how many charges it leaves out.
    assert out["categories"]["energy"]["after"] == pytest.approx(84.0)
    assert out["saved_eur"] == pytest.approx(26 + 20 * 3)
    assert (out["partial_charges"], out["unpriced_by_input"]) == (2, {"other_eur_kwh": 2})
    assert [r["needs"] for r in out["charges"] if r["place"] == "other"] == ["other_eur_kwh"] * 2
    assert [m["partial"] for m in out["months"]] == [True]
    # Entering the price completes the sum.
    priced = _build(_with(other_eur_kwh=0.5), _adding(*aways))
    assert (priced["partial_charges"], priced["unpriced_by_input"], priced["missing"]) == (0, {}, [])
    assert priced["categories"]["energy"]["after"] == pytest.approx(84 + 30)


def test_a_partial_saving_never_reads_as_the_money_covered() -> None:
    away = _charge(_noon(date(2020, 1, 16)), 1, 30.0, "away", supercharger=0)
    cheap = _with(ev_price_eur=5_010.0)  # 10 up front, well under the savings so far
    assert _build(cheap)["break_even"]["state"] == "reached"
    assert _build(cheap, _adding(away))["break_even"] == {"state": "unknown", "date": None}


def test_with_no_charge_priced_the_energy_stays_unknown() -> None:
    away = _charge(_noon(date(2020, 1, 16)), 1, 30.0, "away", supercharger=0)
    out = _build(records=ev_savings.Records([away], [], None))
    assert out["saved_eur"] is None and out["categories"]["energy"]["after"] is None
    assert (out["partial_charges"], out["unpriced_by_input"]) == (0, {"other_eur_kwh": 1})


def _bill(start: int, kwh: float | None, cost: float | None, currency: str | None = "EUR",
          session_id: str = "a") -> BilledSession:
    return BilledSession(session_id, start, start + 1800, kwh, cost, currency)


def _with_bills(*bills: BilledSession, charges: tuple = ()) -> ev_savings.Records:
    return ev_savings.Records([*_RECORDS.charges, *charges], _RECORDS.drives, _RECORDS.first_odometer, bills=bills)


def test_a_bill_replaces_what_the_car_recorded_for_the_same_stop() -> None:
    at = _noon(date(2020, 1, 16))
    # The car noticed the charge 20 minutes after the bill had ended.
    seen = _charge(at + 3000, 0.2, 25.0, "away", supercharger=1)
    out = _build(records=_with_bills(_bill(at, 30.0, 12.0), charges=(seen,)))
    [billed] = [r for r in out["charges"] if r["place"] == "supercharger"]
    assert (billed["kwh"], billed["cost_eur"], billed["rate_eur_kwh"], billed["estimated"]) == (30.0, 12.0, 0.4, False)
    assert out["categories"]["energy"]["after"] == pytest.approx(84 + 12) and out["missing"] == []


def test_a_bill_before_recording_comes_off_the_odometer_estimate() -> None:
    out = _build(records=_with_bills(_bill(_noon(date(2020, 1, 3)), 50.0, 30.0)))
    [gap] = [r for r in out["charges"] if r["place"] == "odometer"]
    # 200 kWh were driven in the gap; 50 of them are on the bill, so 150 are estimated.
    assert (gap["kwh"], gap["km"]) == (pytest.approx(150.0), 1000.0)
    assert out["categories"]["energy"]["after"] == pytest.approx(4 + 30 + 150 * 0.4)


def test_a_bill_by_the_minute_counts_its_money_without_an_energy_figure() -> None:
    out = _build(records=_with_bills(_bill(_noon(date(2020, 1, 16)), None, 7.0)))
    assert out["categories"]["energy"]["after"] == pytest.approx(84 + 7) and out["unpriced_charges"] == 0


@pytest.mark.parametrize(("cost", "currency", "missing"), [
    (9.0, "CHF", "supercharger_currency"),
    (None, None, "supercharger_bill"),
])
def test_a_bill_that_cannot_be_priced_leaves_the_energy_unknown(cost, currency, missing) -> None:
    out = _build(records=_with_bills(_bill(_noon(date(2020, 1, 16)), None, cost, currency)))
    assert out["partial_charges"] == 1 and out["missing"] == [missing]


def test_a_bill_before_the_purchase_is_not_this_cars_cost() -> None:
    out = _build(records=_with_bills(_bill(_noon(date(2019, 12, 1)), 30.0, 12.0)))
    assert not [r for r in out["charges"] if r["place"] == "supercharger"]


def test_the_gap_is_split_over_its_months_and_needs_the_odometer() -> None:
    late = ev_savings.Records([], [], (_noon(date(2020, 2, 10)), 4110.0))
    out = ev_savings.build(_FULL, late, MeterHours({}), _tariff(), 60.0, date(2020, 2, 20))
    assert [(r["month"], r["km"]) for r in out["charges"]] == [("2020-02", 1000.0), ("2020-01", 3100.0)]
    # No home charge to average and no price entered: the cost is unknown, and says which input would fill it.
    assert out["saved_eur"] is None and "estimated_eur_kwh" in out["missing"]
    unknown = _build(_with(purchase_odometer_km=None))
    assert "purchase_odometer_km" in unknown["missing"]


def test_free_charging_before_recording_keeps_the_distance_and_costs_nothing() -> None:
    estimated, free = _build(), _build(_with(before_recording_eur_kwh=0.0))
    assert not [r for r in free["charges"] if r["place"] == "odometer"]
    assert free["km"] == estimated["km"]
    assert [m["km"] for m in free["months"]] == [m["km"] for m in estimated["months"]]
    assert free["categories"]["energy"]["before"] == estimated["categories"]["energy"]["before"]
    # Only the measured home charge is left.
    assert free["categories"]["energy"]["after"] == pytest.approx(4.0)
    assert free["estimated"] is False and free["missing"] == []


def test_free_charging_before_recording_needs_no_efficiency() -> None:
    no_drives = ev_savings.Records(_RECORDS.charges, [], _RECORDS.first_odometer)
    out = _build(_with(ev_kwh_per_100km=None, before_recording_eur_kwh=0.0), no_drives)
    assert out["categories"]["energy"]["after"] == pytest.approx(4.0)
    assert "ev_kwh_per_100km" not in out["missing"] and "estimated_eur_kwh" not in out["missing"]


def test_a_price_for_charging_before_recording_prices_only_that_stretch() -> None:
    out = _build(_with(before_recording_eur_kwh=0.1))
    [gap] = [r for r in out["charges"] if r["place"] == "odometer"]
    assert (gap["rate_eur_kwh"], gap["cost_eur"], gap["estimated"]) == (0.1, pytest.approx(20.0), True)


@pytest.mark.parametrize(("entered", "rate"), [(None, 0.4), (0.25, 0.25)])
def test_free_charging_before_recording_leaves_an_unknown_place_priced(entered: float | None, rate: float) -> None:
    somewhere = _charge(_noon(date(2020, 1, 16)), 1, 10.0, "unknown")
    records = ev_savings.Records([*_RECORDS.charges, somewhere], _RECORDS.drives, _RECORDS.first_odometer)
    out = _build(_with(before_recording_eur_kwh=0.0, estimated_eur_kwh=entered), records)
    [priced] = [r for r in out["charges"] if r["place"] == "unknown"]
    assert priced["rate_eur_kwh"] == pytest.approx(rate) and priced["estimated"]


def test_efficiency_defaults_to_the_recorded_drives() -> None:
    out = _build(_with(ev_kwh_per_100km=None))
    assert out["efficiency"] == {"kwh_per_100km": 15.0, "source": "measured"}


def test_settings_round_trip_and_clear(tmp_path: Path) -> None:
    path = tmp_path / "ev_savings.json"
    assert load_ev_savings_settings(path).to_dict()["ev_price_eur"] is None
    save_ev_savings_settings({
        "purchase_date": "2020-01-01", "ev_price_eur": 20_000, "old_fuel_eur_l": 1.5,
    }, path)
    save_ev_savings_settings({"ev_price_eur": None}, path)
    stored = load_ev_savings_settings(path).to_dict()
    assert (stored["purchase_date"], stored["ev_price_eur"]) == ("2020-01-01", None)
    assert stored["old_fuel_eur_l"] == 1.5


@pytest.mark.parametrize(("records", "current"), [
    ([{"from": "2020-06-01", "value": 1.4}, {"from": "2020-01-01", "value": 1.5}], 1.4),
    ([{"from": "2020-01-01", "value": 1.5}, {"from": "2020-12-01", "value": 1.9}], 1.5),  # the next is not in force yet
    ([{"from": "2020-12-01", "value": 1.9}], 1.9),
    ([], None),
])
def test_stored_dated_values_become_the_one_in_force(tmp_path: Path, records: List[Any], current: float | None) -> None:
    path = tmp_path / "ev_savings.json"
    path.write_text(json.dumps({"old_value_eur": 5000, "old_fuel_eur_l": records}), encoding="utf-8")
    settings = load_ev_savings_settings(path, today=date(2020, 7, 1))
    assert (settings.number("old_fuel_eur_l"), settings.number("old_value_eur")) == (current, 5000)


def test_saving_writes_the_migrated_value(tmp_path: Path) -> None:
    path = tmp_path / "ev_savings.json"
    path.write_text(json.dumps({"ev_insurance_eur_year": [{"from": "2020-01-01", "value": 500}]}), encoding="utf-8")
    save_ev_savings_settings({"charger_eur": 900}, path)
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert (stored["ev_insurance_eur_year"], stored["charger_eur"]) == (500, 900)


@pytest.mark.parametrize("changes", [
    {"nope": 1}, {"ev_price_eur": -1}, {"ev_price_eur": True}, {"purchase_date": "soon"},
    {"old_fuel_eur_l": 0}, {"old_fuel_eur_l": [{"from": "2020-01-01", "value": 1}]},
])
def test_a_refused_value_saves_nothing(tmp_path: Path, changes: Dict[str, Any]) -> None:
    path = tmp_path / "ev_savings.json"
    with pytest.raises(ValueError):
        save_ev_savings_settings({"old_value_eur": 5, **changes}, path)
    assert not path.exists()


def test_the_committed_sample_is_valid() -> None:
    sample = Path(__file__).resolve().parents[3] / "config" / "ev_savings.sample.json"
    settings = load_ev_savings_settings(sample)
    assert settings.purchase_date is not None and settings.number("old_fuel_eur_l")


def test_records_come_from_the_store_with_the_charger_counter(tmp_path: Path) -> None:
    db = tmp_path / "tesla.sqlite3"
    tesla_history.init_db(db)
    tracker = SessionTracker()
    readings: List[ChargerReading] = [
        ChargerReading(**{**{f: None for f in ChargerReading.__dataclass_fields__},
                          "ts": _NIGHT + 60 * i, "state": ChargeState.CHARGING, "power_w": 6000.0,
                          "session_kwh": 0.1 * i, "charge_time_s": 60 * i})
        for i in range(4)
    ]
    for reading in readings:
        record_reading(tracker, reading, db)
    records = ev_savings.read_records(db)
    [charge] = records.charges
    assert [kwh for _, kwh in records.points[charge["start_ts"]]] == pytest.approx([0.0, 0.1, 0.2, 0.3])

"""The solar savings card's domain: what counts, what is unknown, and that electricity matches the bill."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from src.energy.billing.billing import window_summary
from src.energy.billing.tariff import load_tariff
from src.energy.solar import savings
from src.energy.solar.savings_settings import (
    SolarSavingsSettings,
    load_solar_savings_settings,
    save_solar_savings_settings,
)

_SINCE = date(2024, 1, 15)
_NOW = datetime(2024, 3, 1, 0, 0)
_TARIFF = load_tariff(Path(__file__).resolve().parents[3] / "config" / "tariff.sample.json")


def _buckets(first: datetime = datetime(2024, 1, 15), last: datetime = _NOW) -> list:
    hours = int((last - first).total_seconds() // 3600)
    return [{"hour_start": int((first + timedelta(hours=h)).timestamp()),
             "house_wh": 900.0, "import_wh": 400.0, "export_wh": 300.0} for h in range(hours)]


def _settings(**over: object) -> SolarSavingsSettings:
    numbers = {"solar_cost_eur": 8_000.0, "heat_pump_cost_eur": 4_000.0, "works_tax_eur": 200.0,
               "property_tax_eur_year": 300.0, "property_tax_years": 5.0, "works_tax_refund_eur": 100.0,
               "gas_eur_year": 365.25, "opportunity_rate_pct": 0.0}
    statuses = {"income_tax_status": "not_claimed", "property_tax_status": "requested",
                "works_tax_refund_status": "received"}
    for name, value in over.items():
        target = statuses if name.endswith("_status") else numbers
        if value is None:
            target.pop(name, None)
        else:
            target[name] = value
    return SolarSavingsSettings(numbers, statuses)


def _build(settings: SolarSavingsSettings, buckets: list, expected: bool = False) -> dict:
    return savings.build(settings, buckets, _TARIFF, _SINCE, 12, _NOW, expected)


def test_electricity_is_the_billing_summary_of_each_month() -> None:
    buckets = _buckets()
    out = _build(_settings(), buckets)
    assert [m["month"] for m in out["months"]] == ["2024-01", "2024-02", "2024-03"][:len(out["months"])]
    january = window_summary(buckets, _TARIFF, datetime(2024, 1, 15), datetime(2024, 2, 1), _NOW)
    month = out["months"][0]
    assert month["before"]["electricity"] - month["after"]["electricity"] == pytest.approx(
        january["total_solar_benefit"])
    assert january["total_solar_benefit"] > 0
    # 17 January days of a yearly 365.25 baseline, all of it avoided.
    assert month["before"]["heating"] == pytest.approx(17.0)
    assert month["after"]["heating"] == 0


def test_only_confirmed_breaks_count_unless_the_expected_case_is_asked() -> None:
    confirmed = _build(_settings(), _buckets())
    assert confirmed["up_front_eur"] == 12_200 - 100
    assert confirmed["pending"] == ["property_tax"]
    expected = _build(_settings(), _buckets(), expected=True)
    assert expected["up_front_eur"] == 12_200 - 100 - 1_500
    assert expected["pending"] == [] and expected["expected"] is True


def test_an_unknown_cost_or_break_is_named_and_never_counted_as_zero() -> None:
    out = _build(_settings(heat_pump_cost_eur=None, income_tax_status=None, works_tax_refund_eur=None), _buckets())
    assert out["up_front_eur"] is None and out["break_even"]["state"] == "unknown"
    assert {"heat_pump_cost_eur", "permit_fee_eur", "income_tax_status", "works_tax_refund_eur"} <= set(out["missing"])
    # Nothing counted while a break is unknown is unknown, never zero.
    assert out["tax_breaks_eur"] is None


def test_a_month_without_readings_leaves_the_totals_unknown() -> None:
    out = _build(_settings(), _buckets(first=datetime(2024, 2, 1)))
    assert "energy_history" in out["missing"]
    assert out["saved_eur"] is None


def test_an_unknown_gas_baseline_leaves_heating_out_of_the_totals() -> None:
    out = _build(_settings(gas_eur_year=None), _buckets())
    assert out["counted"] == ["electricity"] and "gas_eur_year" in out["missing"]


def test_the_opportunity_cost_uses_the_shared_model() -> None:
    out = _build(_settings(opportunity_rate_pct=10.0), _buckets())
    assert out["categories"]["opportunity"]["saved"] < 0


def test_settings_save_one_value_and_refuse_a_bad_one(tmp_path: Path) -> None:
    path = tmp_path / "solar_savings.json"
    save_solar_savings_settings({"solar_cost_eur": 1000, "property_tax_status": "granted"}, path)
    with pytest.raises(ValueError):
        save_solar_savings_settings({"solar_cost_eur": 5, "property_tax_status": "maybe"}, path)
    stored = load_solar_savings_settings(path)
    assert stored.number("solar_cost_eur") == 1000 and stored.status("property_tax_status") == "granted"
    save_solar_savings_settings({"solar_cost_eur": None}, path)
    assert load_solar_savings_settings(path).number("solar_cost_eur") is None

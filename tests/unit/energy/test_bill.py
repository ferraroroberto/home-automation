"""Bill arithmetic, dated rates and the invoice ledger, on synthetic invoices only.

The fixture invoice is hand-computed below, line by line in invoice order, so a
change to the arithmetic that moves the total by a cent fails here. No figure
comes from a real invoice.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src.energy import invoice_ledger as L
from src.energy.billing import billing as B
from src.energy.billing import tariff as T
from src.energy.billing.bill import Usage, cents, price_usage
from src.energy.billing.rate_history import parse_rate_history, rates_on

# Synthetic invoice read on 2026-03-01 and 2026-03-03, so it bills Mon 2 and
# Tue 3 March (2 days). Hand computation, in invoice order:
#   power         4.6 kW × 2 d × 0.075 = 0.69, × 0.002 = 0.0184 → 0.02,
#                 × 0.0085 = 0.0782 → 0.08                                    → 0.79
#   energy        30 kWh P1 × 0.20 + 15 kWh P2 × 0.14 + 40 kWh P3 × 0.10     → 12.10
#   other         0.012742 €/d × 2 d = 0.0255                                 → 0.03
#   discount      (0.79 + 0.03) × 42.5 % = 0.3485 → 0.35; cap 365 kWh/yr × 2/365
#                 = 2 kWh of 85, 12.10 × 2/85 × 42.5 % = 0.121 → 0.12          → 0.47
#   compensation  150 kWh × 0.06 = 9.00, under the 12.10 energy line          → 9.00
#   taxable       0.79 + 12.10 − 0.47 − 9.00 + 0.03 = 3.45
#   electricity   3.45 × 5.11269632 % = 0.1764 (floor 85 kWh × 0.001 = 0.085) → 0.18
#   meter rental  0.0266 €/d × 2 d = 0.0532                                   → 0.05
#   VAT           (3.45 + 0.18 + 0.05) × 21 % = 0.7728                        → 0.77
#   total         3.45 + 0.18 + 0.05 + 0.77                                   = 4.45
SYNTHETIC_RATES: Dict[str, Any] = {
    "periods": {"P1": {"price_eur_kwh": 0.20}, "P2": {"price_eur_kwh": 0.14},
                "P3": {"price_eur_kwh": 0.10}},
    "vat_pct": 21,
    "electricity_tax_pct": 5.11269632,
    "electricity_tax_eur_kwh": 0.001,
    "fixed": {"power_term_p1_eur_kw_day": 0.075, "power_term_p3_eur_kw_day": 0.002,
              "marketing_margin_eur_kw_day": 0.0085, "meter_rental_eur_day": 0.0266},
    "other_daily_eur": 0.012742,
    "discount": {"pct": 42.5, "annual_cap_kwh": 365},
    "export_eur_kwh": 0.06,
}
SYNTHETIC_INVOICE: Dict[str, Any] = {
    "period_start": "2026-03-01",
    "period_end": "2026-03-03",
    "issued": "2026-03-06",
    "billed_kwh": 85.0,
    "surplus_kwh": 150.0,
    "total_eur": 4.45,
    "rates": SYNTHETIC_RATES,
}


def _hour(day: int, hour: int, import_wh: float = 0.0, export_wh: float = 0.0) -> Dict[str, Any]:
    return {"hour_start": datetime(2026, 3, day, hour).timestamp(),
            "import_wh": import_wh, "export_wh": export_wh, "house_wh": import_wh, "pv_wh": export_wh}


def _synthetic_hours() -> List[Dict[str, Any]]:
    """85 kWh net import (30 P1, 15 P2, 40 P3) and 150 kWh net export."""
    hours = [_hour(2, h, import_wh=10_000) for h in (10, 11, 12)]           # P1 punta
    hours += [_hour(2, h, import_wh=5_000) for h in (8, 9, 14)]             # P2 llano
    hours += [_hour(2, h, import_wh=10_000) for h in (0, 1, 2, 3)]          # P3 valle
    hours.append(_hour(2, 15, import_wh=2_000, export_wh=2_000))            # nets to nothing
    hours += [_hour(3, h, export_wh=30_000) for h in (10, 11, 12, 13, 14)]  # surplus
    return hours


@pytest.fixture()
def stores(tmp_path: Path) -> Dict[str, Path]:
    tariff_path = tmp_path / "tariff.json"
    tariff_path.write_text(json.dumps({
        "currency": "EUR", "tariff_name": "Synthetic", "calendar": "2.0TD",
        "periods": {"P1": {"label": "Peak", "price_eur_kwh": 0.5},
                    "P2": {"label": "Standard", "price_eur_kwh": 0.5},
                    "P3": {"label": "Off-peak", "price_eur_kwh": 0.5}},
        "vat_pct": 10, "electricity_tax_eur_kwh": 0.001,
        "fixed": {"contracted_power_kw": 4.6},
        "export_rates": [{"effective_from": "2026-01-01", "export_eur_kwh": 0.0}],
    }), encoding="utf-8")
    return {"tariff": tariff_path, "ledger": tmp_path / "invoices.json"}


def _record(stores: Dict[str, Path], invoice: Dict[str, Any]) -> T.Tariff:
    L.record_invoice(invoice, stores["ledger"], stores["tariff"])
    return T.load_tariff(stores["tariff"])


def _invoice_window(invoice: Dict[str, Any]) -> tuple:
    return B.invoice_window(invoice)


# --------------------------------------------------------------- the fixture invoice
def test_synthetic_invoice_reproduces_its_total_to_the_cent(stores) -> None:
    tariff = _record(stores, SYNTHETIC_INVOICE)
    start, end = _invoice_window(SYNTHETIC_INVOICE)

    bill = B.window_bill(_synthetic_hours(), tariff, start, end, now=datetime(2026, 4, 1))

    assert bill["lines"] == {
        "power": 0.79, "energy": 12.10, "discount": 0.47, "compensation": 9.00,
        "other": 0.03, "electricity_tax": 0.18, "meter_rental": 0.05, "one_off": 0.0,
        "vat": 0.77,
    }
    assert bill["total"] == SYNTHETIC_INVOICE["total_eur"]
    assert bill["import_kwh"] == SYNTHETIC_INVOICE["billed_kwh"]
    assert bill["export_kwh"] == SYNTHETIC_INVOICE["surplus_kwh"]
    assert bill["discount_cap_kwh"] == 2.0
    assert bill["discount_cap_used_pct"] == 4250.0  # 85 kWh against a 2 kWh cap


def test_compensation_never_exceeds_the_energy_line() -> None:
    rates = parse_rate_history({"periods": {"P3": {"price_eur_kwh": 0.10}}})[0]
    usage = Usage(rates=rates, days=1, import_kwh_by_period={"P3": 10.0},
                  export_kwh=100.0, export_value_eur=6.0)

    lines = price_usage(usage, contracted_power_kw=0.0)

    assert lines["energy"] == 1.00
    assert lines["compensation"] == 1.00


def test_per_kwh_tax_without_a_percentage_is_the_whole_tax() -> None:
    rates = parse_rate_history({"periods": {"P3": {"price_eur_kwh": 0.10}},
                                "electricity_tax_eur_kwh": 0.001})[0]
    usage = Usage(rates=rates, days=1, import_kwh_by_period={"P3": 500.0})

    assert price_usage(usage, 0.0)["electricity_tax"] == 0.50


def test_unused_cap_carries_into_the_next_period(stores) -> None:
    tariff = _record(stores, dict(SYNTHETIC_INVOICE, billed_kwh=0.5))
    following = dict(SYNTHETIC_INVOICE, period_start="2026-03-03", period_end="2026-03-05",
                      rates={"vat_pct": 21})
    _record(stores, following)

    carries = B.discount_carries(L.load_invoices(stores["ledger"]), T.load_tariff(stores["tariff"]))

    assert carries["2026-03-01_2026-03-03"] == 0.0
    assert carries["2026-03-03_2026-03-05"] == pytest.approx(1.5)  # 2 kWh cap, 0.5 billed
    assert carries["next"] == 0.0  # the second period billed 85 kWh against 3.5
    assert tariff.rates_on(date(2026, 3, 2)).discount_pct == 42.5


def test_one_off_charge_is_taxed_by_vat_only() -> None:
    rates = parse_rate_history({"periods": {"P3": {"price_eur_kwh": 0.10}}, "vat_pct": 21,
                                "electricity_tax_pct": 5.0})[0]
    usage = Usage(rates=rates, days=1, import_kwh_by_period={"P3": 10.0}, one_off_eur=9.04)

    lines = price_usage(usage, 0.0)

    assert lines["electricity_tax"] == 0.05  # 1.00 × 5 %, not 10.04 × 5 %
    assert lines["vat"] == 2.12              # (1.00 + 0.05 + 9.04) × 21 % = 2.1189


def test_cents_rounds_half_up_like_an_invoice() -> None:
    assert cents(0.125) == 0.13
    assert cents(2.675) == 2.68


# --------------------------------------------------------------- dated rates
def test_adding_a_newer_invoice_leaves_earlier_estimates_unchanged(stores) -> None:
    hours = _synthetic_hours()
    start, end = _invoice_window(SYNTHETIC_INVOICE)
    before = B.window_bill(hours, _record(stores, SYNTHETIC_INVOICE), start, end, now=datetime(2026, 4, 1))

    newer = dict(SYNTHETIC_INVOICE, period_start="2026-03-03", period_end="2026-04-02",
                 issued="2026-04-06", total_eur=99.0,
                 rates={"periods": {"P1": {"price_eur_kwh": 0.9}}, "vat_pct": 10,
                        "discount": {"pct": 0}, "export_eur_kwh": 0.01})
    tariff = _record(stores, newer)
    after = B.window_bill(hours, tariff, start, end, now=datetime(2026, 4, 1))

    assert after == before
    assert tariff.rates_on(date(2026, 3, 10)).price("P1") == 0.9
    assert tariff.rates_on(date(2026, 3, 10)).price("P2") == 0.14  # inherited, not reset
    assert T.rate_for(datetime(2026, 3, 3, 12), tariff) == 0.06
    assert T.rate_for(datetime(2026, 3, 10, 12), tariff) == 0.01


def test_a_window_across_a_rate_change_prices_each_side_at_its_own_rates() -> None:
    history = parse_rate_history({
        "periods": {"P3": {"price_eur_kwh": 0.10}},
        "rate_history": [{"effective_from": "2026-03-08", "periods": {"P3": {"price_eur_kwh": 0.30}}}],
    })
    tariff = T.Tariff(currency="EUR", name="t", calendar="2.0TD", rate_history=history,
                      export_rates=[], periods={"P3": T.Period("P3", "Off-peak")},
                      period_order=["P3"], holidays=frozenset(), fixed={}, configured=True)
    # Two Saturday-night hours (all valle), one each side of the change.
    hours = [_hour(7, 2, import_wh=1000), _hour(14, 2, import_wh=1000)]

    bill = B.window_bill(hours, tariff, datetime(2026, 3, 7), datetime(2026, 3, 15),
                         now=datetime(2026, 4, 1))

    assert bill["lines"]["energy"] == 0.40
    assert rates_on(history, date(2026, 3, 7)).price("P3") == 0.10


def test_rate_history_rejects_an_unknown_field() -> None:
    with pytest.raises(ValueError, match="unknown"):
        parse_rate_history({"rate_history": [{"effective_from": "2026-01-01", "vat": 21}]})


# --------------------------------------------------------------- missing data
def test_missing_hours_are_counted_not_priced_as_zero(stores) -> None:
    tariff = _record(stores, SYNTHETIC_INVOICE)
    start, end = _invoice_window(SYNTHETIC_INVOICE)
    hours = _synthetic_hours()

    measured = B.window_bill(hours, tariff, start, end, now=datetime(2026, 4, 1))
    filled = B.window_bill(hours, tariff, start, end, now=datetime(2026, 4, 1), fill=True)

    assert measured["expected_hours"] == 48
    assert measured["missing_hours"] == 48 - len(hours)
    assert filled["import_kwh"] > measured["import_kwh"]


def test_hours_still_to_come_are_not_missing(stores) -> None:
    tariff = _record(stores, SYNTHETIC_INVOICE)
    now = datetime(2026, 3, 2, 12)

    bill = B.window_bill(_synthetic_hours(), tariff, datetime(2026, 3, 2), datetime(2026, 3, 4), now=now)

    assert bill["expected_hours"] == 12


# --------------------------------------------------------------- ledger + periods
def test_record_invoice_writes_the_ledger_and_its_rate_entry(stores) -> None:
    _record(stores, SYNTHETIC_INVOICE)

    ledger = json.loads(stores["ledger"].read_text(encoding="utf-8"))["invoices"]
    tariff_raw = json.loads(stores["tariff"].read_text(encoding="utf-8"))
    assert [inv["id"] for inv in ledger] == ["2026-03-01_2026-03-03"]
    entry = tariff_raw["rate_history"][0]
    assert entry["effective_from"] == "2026-03-02"
    assert entry["source"] == "2026-03-01_2026-03-03"
    assert "export_eur_kwh" not in entry
    assert {"effective_from": "2026-03-02", "export_eur_kwh": 0.06} in tariff_raw["export_rates"]


def test_record_invoice_with_bad_rates_writes_nothing(stores) -> None:
    before = stores["tariff"].read_text(encoding="utf-8")
    bad = dict(SYNTHETIC_INVOICE, rates={"vat": 21})

    with pytest.raises(ValueError):
        L.record_invoice(bad, stores["ledger"], stores["tariff"])

    assert stores["tariff"].read_text(encoding="utf-8") == before
    assert not stores["ledger"].exists()


def test_billing_periods_compare_the_last_bill_and_project_the_running_one(stores) -> None:
    tariff = _record(stores, SYNTHETIC_INVOICE)
    hours = _synthetic_hours()
    now = datetime(2026, 3, 5, 0)

    out = B.billing_periods(tariff, L.load_invoices(stores["ledger"]),
                            lambda start, end: hours, now=now)

    last = out["billed"][0]
    assert last["billed_total"] == 4.45
    assert last["estimate"] == 4.45
    assert out["prices_from"]["id"] == "2026-03-01_2026-03-03"
    assert out["prices_from"]["stale"] is False
    current = out["current"]
    assert current["period_start"] == "2026-03-03"
    assert current["estimate"] is True
    assert current["projected"] >= current["so_far"]


def test_prices_are_stale_after_45_days() -> None:
    invoice = {"period_end": "2026-03-04", "issued": "2026-03-06"}

    assert L.invoice_age(invoice, date(2026, 4, 20))["stale"] is False
    assert L.invoice_age(invoice, date(2026, 4, 21))["stale"] is True


def test_no_invoices_means_no_billing_periods() -> None:
    out = B.billing_periods(T.load_tariff(Path("missing")), [], lambda s, e: [])

    assert out == {"prices_from": None, "current": None, "billed": []}

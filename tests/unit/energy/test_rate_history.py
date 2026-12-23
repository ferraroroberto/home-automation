"""A newer power-term price wins whichever unit (per day or per year) wrote it."""

from __future__ import annotations

import pytest

from src.energy.billing.rate_history import parse_rate_history, upsert_entry

_YEAR = 365.0
_TERMS = ("power_term_p1", "power_term_p3", "marketing_margin")


def _fixed(unit: str, value: float) -> dict:
    return {f"{name}_eur_kw_{unit}": value for name in _TERMS}


def test_newer_per_year_entry_overrides_older_per_day_for_all_terms() -> None:
    history = parse_rate_history({"rate_history": [
        {"effective_from": "2026-01-01", "fixed": _fixed("day", 0.10)},
        {"effective_from": "2026-02-01", "fixed": _fixed("year", 73.0)},
    ]})
    assert history[-1].power_terms_eur_kw_day == pytest.approx((73.0 / _YEAR,) * 3)
    assert history[1].power_terms_eur_kw_day == pytest.approx((0.10,) * 3)


def test_newer_per_day_entry_overrides_older_per_year_for_all_terms() -> None:
    history = parse_rate_history({"rate_history": [
        {"effective_from": "2026-01-01", "fixed": _fixed("year", 73.0)},
        {"effective_from": "2026-02-01", "fixed": _fixed("day", 0.30)},
    ]})
    assert history[-1].power_terms_eur_kw_day == pytest.approx((0.30,) * 3)
    assert history[1].power_terms_eur_kw_day == pytest.approx((73.0 / _YEAR,) * 3)


def test_base_per_day_is_overridden_by_a_dated_per_year_entry() -> None:
    history = parse_rate_history({
        "fixed": _fixed("day", 0.10),
        "rate_history": [{"effective_from": "2026-02-01", "fixed": _fixed("year", 73.0)}],
    })
    assert history[0].power_terms_eur_kw_day == pytest.approx((0.10,) * 3)
    assert history[-1].power_terms_eur_kw_day == pytest.approx((73.0 / _YEAR,) * 3)


def test_entry_changing_one_term_keeps_the_other_terms_inherited() -> None:
    history = parse_rate_history({"rate_history": [
        {"effective_from": "2026-01-01", "fixed": _fixed("day", 0.10)},
        {"effective_from": "2026-02-01", "fixed": {"power_term_p1_eur_kw_year": 73.0}},
    ]})
    assert history[-1].power_terms_eur_kw_day == pytest.approx((73.0 / _YEAR, 0.10, 0.10))


def test_entry_setting_both_units_of_a_term_keeps_the_per_day_value() -> None:
    history = parse_rate_history({"rate_history": [
        {"effective_from": "2026-01-01",
         "fixed": {"power_term_p1_eur_kw_day": 0.20, "power_term_p1_eur_kw_year": 73.0}},
    ]})
    assert history[-1].power_terms_eur_kw_day[0] == pytest.approx(0.20)


def test_entry_with_contracted_power_is_refused() -> None:
    raw = {
        "fixed": {"contracted_power_kw": 4.6},
        "rate_history": [{"effective_from": "2026-02-01", "fixed": {"contracted_power_kw": 3.3}}],
    }
    with pytest.raises(ValueError, match=r"rate_history\[0\]\.fixed\.contracted_power_kw is not dated"):
        parse_rate_history(raw)


def test_recording_an_entry_with_contracted_power_is_refused() -> None:
    raw = {"fixed": {"contracted_power_kw": 4.6}, "rate_history": []}
    entry = {"effective_from": "2026-02-01", "fixed": {"contracted_power_kw": 3.3}}
    with pytest.raises(ValueError, match="contracted_power_kw is not dated"):
        upsert_entry(raw, entry)


def test_base_contracted_power_is_still_accepted() -> None:
    assert len(parse_rate_history({"fixed": {"contracted_power_kw": 4.6}})) == 1

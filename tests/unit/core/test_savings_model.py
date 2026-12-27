"""The arithmetic the savings cards share: compounding and the break-even."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from src import savings_model

_TODAY = date(2020, 1, 20)


def _months(*days_saved: float) -> list:
    return [{"month": "2020-01", "after": {"energy": 0.0}, "before": {"energy": sum(days_saved)}}]


def _summary(up_front: float, saved: float, rate: float, since: date = date(2020, 1, 16)) -> dict:
    return savings_model.summarize(_months(saved), ("energy",), "energy", up_front, rate, since, _TODAY)


def test_a_return_compounds_over_the_days() -> None:
    # 10,000 at 10% for 1,461 days, which is four years: 10,000 x (1.1^4 - 1).
    assert savings_model.forgone_return(10_000, 10.0, 1461) == pytest.approx(4_641)
    assert savings_model.forgone_return(10_000, 10.0, 0) == 0
    # Money never paid has no return to forgo.
    assert savings_model.forgone_return(-500, 10.0, 1461) == 0


def test_the_months_add_up_to_the_compounded_return() -> None:
    since, today = date(2020, 1, 1), date(2023, 12, 31)
    months = [{"month": m, "after": {"energy": 0.0}, "before": {"energy": 0.0}}
              for m in savings_model.days_by_month(since, today)]
    out = savings_model.summarize(months, ("energy",), "energy", 10_000.0, 10.0, since, today)
    assert sum(m["after"]["opportunity"] for m in out["months"]) == pytest.approx(4_641)
    assert out["categories"]["opportunity"]["saved"] == pytest.approx(-4_641)


def test_break_even_states() -> None:
    assert _summary(100, 100, 0.0)["break_even"]["state"] == "reached"
    assert _summary(100, -1, 0.0)["break_even"]["state"] == "not_at_this_rate"
    assert _summary(1e9, 0.01, 0.0)["break_even"]["state"] == "not_at_this_rate"
    assert _summary(100, 100, 10.0)["break_even"]["state"] == "projected"
    # Saving 1 a day against 100,000 that earns far more than that: never.
    assert _summary(100_000, 5, 10.0)["break_even"]["state"] == "not_at_this_rate"


def test_the_break_even_is_the_first_day_the_savings_reach_the_grown_amount() -> None:
    out = _summary(1_000, 50, 10.0)  # five days at 10 a day
    days = (date.fromisoformat(out["break_even"]["date"]) - _TODAY).days

    def short(left: int) -> float:
        return 1_000 + savings_model.forgone_return(1_000, 10.0, 5 + left) - (50 + 10 * left)

    assert short(days) <= 0 < short(days - 1)
    assert date.fromisoformat(out["break_even"]["date"]) > _TODAY + timedelta(days=95)

"""The shared schedule entry: cleaning, the due run, the next run, one-offs.

Pure functions on a passed-in clock; naive clocks are home wall time.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest

from src._schedule_store import (
    DAYS,
    DailyFireLatch,
    FireLatchPolicy,
    ScheduleCore,
    clean_core,
    due_occurrence,
    next_fire,
    spend_one_off,
)
from src.local_time import HOME_TZ

GRACE = FireLatchPolicy(name="t", file_name="t.json", window="grace")
GRACE_BACK = FireLatchPolicy(name="t", file_name="t.json", window="grace", look_back=True)
REST = FireLatchPolicy(name="t", file_name="t.json", window="rest_of_day", look_back=True)

# 2026-10-05 is a Monday; the zone changes on 2026-10-25 and 2027-03-28.
MON = datetime(2026, 10, 5, 8, 0, 30)


def _utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


# ---------------------------------------------------------------- cleaning
def test_entry_stored_before_dates_existed_reads_as_recurring() -> None:
    raw = {"id": "a", "enabled": True, "time": "21:30", "days": ["sat"]}
    entry = ScheduleCore(**clean_core(raw, "fallback", "08:00"))
    assert entry == ScheduleCore(id="a", time="21:30", days=["sat"], date=None)


@pytest.mark.parametrize(
    "raw, date", [("2026-10-05", "2026-10-05"), ("2026-02-30", None), ("soon", None), (5, None)]
)
def test_date_is_cleaned(raw: object, date: Optional[str]) -> None:
    assert clean_core({"date": raw}, "f", "08:00")["date"] == date


def test_no_days_means_every_day() -> None:
    assert ScheduleCore(id="a").days == list(DAYS)


# --------------------------------------------------------------- due: days
@pytest.mark.parametrize(
    "entry, now, due",
    [
        (ScheduleCore(id="a", days=["mon"]), MON, "2026-10-05"),
        (ScheduleCore(id="a", days=["tue"]), MON, None),
        (ScheduleCore(id="a"), MON, "2026-10-05"),
        (ScheduleCore(id="a", time="08:01"), MON, None),  # not yet
        (ScheduleCore(id="a"), MON.replace(minute=1, second=59), "2026-10-05"),
        (ScheduleCore(id="a"), MON.replace(minute=2, second=0), None),  # past the grace
        # A one-off runs on its date and ignores days.
        (ScheduleCore(id="a", date="2026-10-05", days=["sun"]), MON, "2026-10-05"),
        (ScheduleCore(id="a", date="2026-10-06"), MON, None),
        (ScheduleCore(id="a", date="2026-10-04"), MON, None),
    ],
)
def test_due_on_days_and_date(entry: ScheduleCore, now: datetime, due: Optional[str]) -> None:
    assert due_occurrence(entry, now, GRACE, 120) == due


# --------------------------------------------- due: missed runs and midnight
@pytest.mark.parametrize(
    "policy, hour, due",
    [(GRACE, 9, None), (GRACE_BACK, 9, None), (REST, 9, "2026-10-05"), (REST, 23, "2026-10-05")],
)
def test_missed_run_by_policy(policy: FireLatchPolicy, hour: int, due: Optional[str]) -> None:
    assert due_occurrence(ScheduleCore(id="a"), MON.replace(hour=hour), policy, 120) == due


@pytest.mark.parametrize(
    "policy, due", [(GRACE, None), (GRACE_BACK, "2026-10-05"), (REST, "2026-10-05")]
)
def test_run_just_before_midnight_belongs_to_its_own_day(
    policy: FireLatchPolicy, due: Optional[str]
) -> None:
    after_midnight = datetime(2026, 10, 6, 0, 0, 30)
    for entry in (
        ScheduleCore(id="a", time="23:59", days=["mon"]),
        ScheduleCore(id="a", time="23:59", date="2026-10-05"),
    ):
        assert due_occurrence(entry, after_midnight, policy, 120) == due
        assert due_occurrence(entry, after_midnight.replace(minute=5), policy, 120) is None


def test_look_back_never_spends_the_new_day(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A daily 23:59 run caught at 00:00 spends Monday; Tuesday's still fires."""
    monkeypatch.setattr("src.activity_log.LOGS_DIR", tmp_path)
    entry = ScheduleCore(id="a", time="23:59")
    latch = DailyFireLatch(GRACE_BACK)
    fired = []
    for now in (datetime(2026, 10, 6, 0, 0, 10), datetime(2026, 10, 6, 0, 0, 50),
                datetime(2026, 10, 6, 23, 59, 10)):
        day = due_occurrence(entry, now, GRACE_BACK, 120)
        if day and not latch.fired(entry.id, day):
            latch.mark(entry.id, day)
            fired.append(day)
    assert fired == ["2026-10-05", "2026-10-06"]


def test_latch_keeps_yesterday_and_today_only(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.activity_log.LOGS_DIR", tmp_path)
    latch = DailyFireLatch(GRACE_BACK)
    latch.mark("old", "2026-10-04")
    latch.mark("morning", "2026-10-06")
    latch.mark("late", "2026-10-05")  # caught after midnight, later than "morning"
    assert latch.days == {"morning": "2026-10-06", "late": "2026-10-05"}
    latch.mark("next", "2026-10-07")
    assert latch.days == {"morning": "2026-10-06", "next": "2026-10-07"}


# ----------------------------------------------------------------- due: DST
def test_spring_gap_runs_at_the_first_instant_after_it() -> None:
    """02:30 does not exist on 2027-03-28; 01:00 UTC is 03:00 home time."""
    entry = ScheduleCore(id="a", time="02:30")
    assert due_occurrence(entry, _utc(2027, 3, 28, 0, 59, 59), GRACE, 120) is None
    assert due_occurrence(entry, _utc(2027, 3, 28, 1, 0, 30), GRACE, 120) == "2027-03-28"
    assert due_occurrence(entry, _utc(2027, 3, 28, 1, 30, 30), GRACE, 120) is None
    assert next_fire(entry, _utc(2027, 3, 28, 0, 0)) == _utc(2027, 3, 28, 1, 0)


def test_autumn_repeat_runs_once_at_its_first_occurrence() -> None:
    """02:30 happens at 00:30 and 01:30 UTC on 2026-10-25."""
    entry = ScheduleCore(id="a", time="02:30")
    assert due_occurrence(entry, _utc(2026, 10, 25, 0, 30, 30), GRACE, 120) == "2026-10-25"
    assert due_occurrence(entry, _utc(2026, 10, 25, 1, 30, 30), GRACE, 120) is None


@pytest.mark.parametrize("day, utc_hour", [((2026, 10, 24), 6), ((2026, 10, 25), 7),
                                           ((2027, 3, 27), 7), ((2027, 3, 28), 6)])
def test_wall_time_holds_across_both_changes(day: tuple, utc_hour: int) -> None:
    entry = ScheduleCore(id="a", time="08:00")
    run = _utc(*day, utc_hour, 0)
    assert due_occurrence(entry, run + timedelta(seconds=10), GRACE, 120) is not None
    assert due_occurrence(entry, run - timedelta(seconds=10), GRACE, 120) is None
    assert next_fire(entry, run - timedelta(hours=1)) == run


# --------------------------------------------------------------- next_fire
@pytest.mark.parametrize(
    "entry, expected",
    [
        (ScheduleCore(id="a", time="09:00"), datetime(2026, 10, 5, 9, 0)),
        (ScheduleCore(id="a", time="07:00"), datetime(2026, 10, 6, 7, 0)),
        (ScheduleCore(id="a", time="07:00", days=["mon"]), datetime(2026, 10, 12, 7, 0)),
        (ScheduleCore(id="a", time="07:00", days=["sat"]), datetime(2026, 10, 10, 7, 0)),
        (ScheduleCore(id="a", date="2026-12-24"), datetime(2026, 12, 24, 8, 0)),
        (ScheduleCore(id="a", date="2026-10-05"), None),  # 08:00 today has passed
        (ScheduleCore(id="a", enabled=False), None),
    ],
)
def test_next_fire(entry: ScheduleCore, expected: Optional[datetime]) -> None:
    got = next_fire(entry, MON)
    assert got == (expected.replace(tzinfo=HOME_TZ) if expected else None)


# ---------------------------------------------------------------- one-offs
def test_spend_one_off_switches_off_only_the_unchanged_entry() -> None:
    once = ScheduleCore(id="once", date="2026-10-05")
    daily = ScheduleCore(id="daily")
    spent = spend_one_off([daily, once], once)
    assert spent == [daily, ScheduleCore(id="once", date="2026-10-05", enabled=False)]
    assert spend_one_off([daily], daily) is None
    edited = ScheduleCore(id="once", date="2026-10-06")
    assert spend_one_off([daily, edited], once) is None

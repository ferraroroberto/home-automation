"""One day of an AC preset: the stretches between switches, and the recorded day."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, List

from src import telemetry
from src.devices.hvac import hvac_day_plan as day_plan
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.local_time import HOME_TZ

TUESDAY = date(2026, 1, 6)
SATURDAY = date(2026, 1, 10)


def _entry(entry_id: str, time: str, power: bool = True, **kw: Any) -> ScheduleEntry:
    kw.setdefault("operation_mode", "Heat" if power else None)
    return ScheduleEntry(id=entry_id, time=time, power=power, **kw)


def _shape(segments: List[day_plan.Segment]) -> List[tuple]:
    return [(s.start, s.end, s.power, s.aim_c, s.aim_source, s.boost_c) for s in segments]


def test_the_day_starts_where_the_evening_before_left_the_unit() -> None:
    rule = TempRule(enabled=True, heat_target=20.0, weekend_heat_target=22.0,
                    boost_enabled=True, boost_offset_c=2.0)
    entries = [_entry("morning-off", "08:00", power=False), _entry("evening-on", "22:00")]

    assert _shape(day_plan.day_segments(rule, entries, TUESDAY)) == [
        (0, 480, True, 20.0, "rule", 22.0),
        (480, 1320, False, None, None, None),
        (1320, 1440, True, 20.0, "rule", 22.0),
    ]
    # Saturday's rule target applies on the weekend, boost shifting it too.
    assert day_plan.day_segments(rule, entries, SATURDAY)[0].aim_c == 22.0
    assert day_plan.day_segments(rule, entries, SATURDAY)[0].boost_c == 24.0


def test_without_an_active_rule_the_aim_is_the_scheduled_set_temperature() -> None:
    entries = [
        _entry("on", "07:00", set_temperature=21.0),
        # No set temperature: the unit keeps the one it had.
        _entry("cool", "12:00", operation_mode="Cool"),
        _entry("off", "18:30", power=False),
        _entry("summer", "15:00", enabled=False, set_temperature=26.0),
    ]
    segments = day_plan.day_segments(TempRule(enabled=False, heat_target=19.0), entries, TUESDAY)

    assert [(s.start, s.power, s.mode, s.aim_c, s.aim_source) for s in segments] == [
        (0, False, None, None, None),
        (420, True, "Heat", 21.0, "schedule"),
        (720, True, "Cool", 21.0, "schedule"),
        (1110, False, "Cool", None, None),
    ]


def test_a_unit_the_plan_never_names_has_one_unknown_stretch() -> None:
    assert _shape(day_plan.day_segments(None, [], TUESDAY)) == [(0, 1440, None, None, None, None)]


def test_a_one_off_runs_on_its_date_only_and_repeats_draw_no_step() -> None:
    entries = [
        _entry("on", "06:00", days=["tue"]),
        _entry("again", "09:00", days=["tue"]),
        _entry("trip", "10:00", power=False, date=TUESDAY.isoformat()),
    ]
    rule = TempRule(enabled=True, heat_target=20.0)

    tuesday = day_plan.day_segments(rule, entries, TUESDAY)
    # Last Tuesday's runs left it on, so the repeats at 06:00 and 09:00 change nothing.
    assert [(s.start, s.end, s.power) for s in tuesday] == [(0, 600, True), (600, 1440, False)]
    # A week later the one-off is spent; the day carries over from Tuesday's last run.
    later = day_plan.day_segments(rule, entries, date(2026, 1, 13))
    assert [(s.start, s.end, s.power) for s in later] == [(0, 1440, True)]


def test_each_entry_that_runs_is_a_point_naming_the_field_that_sets_its_aim() -> None:
    rule = TempRule(enabled=True, heat_target=20.0, weekend_heat_target=22.0)
    entries = [
        _entry("on", "07:00", set_temperature=24.0),
        _entry("fan", "12:00", operation_mode="Fan", set_temperature=23.0),
        _entry("off", "22:00", power=False),
        _entry("idle", "23:00", enabled=False),
    ]

    def shape(day: date) -> List[tuple]:
        return [(p.entry_id, p.minute, p.power, p.aim_c, p.aim_field)
                for p in day_plan.day_points(rule, entries, day)]

    # The rule steers Heat, so its target is what a drag edits; Fan it does not.
    assert shape(TUESDAY) == [
        ("on", 420, True, 20.0, "heat_target"),
        ("fan", 720, True, 23.0, "set_temperature"),
        ("off", 1320, False, None, None),
    ]
    assert shape(SATURDAY)[0] == ("on", 420, True, 22.0, "weekend_heat_target")
    # Without a weekend target the weekday one also serves Saturday.
    weekday_only = TempRule(enabled=True, heat_target=20.0)
    assert day_plan.day_points(weekday_only, entries, SATURDAY)[0].aim_field == "heat_target"


def test_comparable_days_are_the_same_kind_closest_outdoor_first() -> None:
    today = date(2026, 1, 15)  # Thursday
    means = {date(2026, 1, 14): 12.0, date(2026, 1, 13): 9.5, date(2026, 1, 12): 9.5,
             date(2026, 1, 11): 9.0}
    ranked = day_plan.comparable_days(TUESDAY, today, means, target_mean=9.4)

    # The tie at 0.1 °C goes to the newer day; the Sunday is never a weekday's match.
    assert ranked[:3] == [date(2026, 1, 13), date(2026, 1, 12), date(2026, 1, 14)]
    assert date(2026, 1, 11) not in ranked
    assert all(d < today for d in ranked)
    assert len(ranked) <= day_plan.LOOKBACK_DAYS
    # Without the target's outdoor mean the newest same-kind day comes first.
    assert day_plan.comparable_days(TUESDAY, today, means, None)[0] == date(2026, 1, 14)


def test_recorded_day_reads_local_hours_from_the_rollups() -> None:
    telemetry.init_db()
    start = int(datetime(2026, 1, 6, tzinfo=HOME_TZ).timestamp())
    with telemetry._connect() as conn:
        for hour in range(24):
            for uid, value in (("u1", 18.0 + hour / 10), ("u2", None)):
                conn.execute(
                    "INSERT INTO rollup_hourly (hour_start, domain, entity_id, metric, n, num_n, avg_num)"
                    " VALUES (?, 'hvac', ?, 'room_temperature', 1, 1, ?)",
                    (start + hour * 3600, uid, value),
                )
        # The day before and another metric stay out.
        conn.execute(
            "INSERT INTO rollup_hourly (hour_start, domain, entity_id, metric, n, num_n, avg_num)"
            " VALUES (?, 'hvac', 'u1', 'room_temperature', 1, 1, 5.0)", (start - 3600,))
        conn.execute(
            "INSERT INTO rollup_hourly (hour_start, domain, entity_id, metric, n, num_n, avg_num)"
            " VALUES (?, 'hvac', 'u1', 'set_temperature', 1, 1, 30.0)", (start,))
        conn.commit()

    recorded = day_plan.recorded_day(TUESDAY)

    assert recorded["u1"][0] == 18.0 and recorded["u1"][23] == 20.3
    assert "u2" not in recorded
    assert day_plan.recorded_enough(recorded, ["u1"])
    assert not day_plan.recorded_enough(recorded, ["u2"])

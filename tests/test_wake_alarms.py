from __future__ import annotations

import asyncio
from datetime import datetime

from src import wake_alarms as store
from src._schedule_store import DAYS, due_occurrence, next_fire
from src.local_time import HOME_TZ
from src.wake_alarms import (
    WakeAlarmEntry,
    clean_entry,
    describe_alarm,
    load_wake_alarms,
    parse_spoken_alarm,
    set_wake_alarms,
    soonest_enabled,
    upcoming,
)
from src.wake_timers import cancel_timer, create_timer, list_timers, mark_expired

# A fixed Wednesday 09:00 reference for the spoken-phrase / next-fire tests.
_NOW = datetime(2026, 7, 1, 9, 0, 0)


def test_wake_alarm_store_normalizes_and_persists(tmp_path) -> None:
    path = tmp_path / "wake_alarms.json"

    entries = set_wake_alarms(
        [
            {
                "id": " weekday wakeup ",
                "label": "Wake up",
                "enabled": True,
                "time": "7am",
                "days": ["MON", "fri", "bad"],
            },
            {
                "id": "",
                "label": "",
                "enabled": False,
                "time": "05:30",
                "days": [],
                "date": "2026-08-12",
            },
        ],
        path=path,
    )

    assert entries[0].id == "weekday-wakeup"
    assert entries[0].time == "07:00"  # invalid time falls back to default
    assert entries[0].days == ["mon", "fri"]
    assert entries[0].date is None
    assert entries[1].id == "alarm-2"
    assert entries[1].enabled is False
    assert entries[1].date == "2026-08-12"
    assert load_wake_alarms(path=path) == entries


def test_wake_alarm_invalid_date_falls_back_to_recurring(tmp_path) -> None:
    path = tmp_path / "wake_alarms.json"
    entries = set_wake_alarms([{"id": "x", "time": "08:00", "date": "not-a-date"}], path=path)
    assert entries[0].date is None
    assert entries[0].days == list(DAYS)


def test_wake_alarm_due_window() -> None:
    import app.webapp.wake_alarm_automation as engine

    def due(entry: WakeAlarmEntry, *when: int):
        return due_occurrence(entry, datetime(*when), engine.FIRE_LATCH_POLICY, 120)

    wake = WakeAlarmEntry(id="wake", time="07:00", days=["mon", "tue"])
    assert due(wake, 2026, 6, 22, 7, 0, 30) == "2026-06-22"
    assert due(wake, 2026, 6, 22, 7, 3, 0) is None
    assert due(wake, 2026, 6, 24, 7, 0, 30) is None  # wrong weekday

    bedtime = WakeAlarmEntry(id="bedtime", time="23:59", days=["fri"])
    assert due(bedtime, 2026, 7, 4, 0, 0, 30) == "2026-07-03"
    assert due(bedtime, 2026, 7, 4, 0, 1, 1) is None

    once = WakeAlarmEntry(id="once", time="05:30", days=["mon"], date="2026-08-12")
    assert due(once, 2026, 8, 12, 5, 30, 10) == "2026-08-12"
    assert due(once, 2026, 8, 13, 5, 30, 10) is None
    assert due(once, 2026, 8, 5, 5, 30, 10) is None


def test_wake_alarm_tick_fires_once_and_disables_one_shot(monkeypatch, tmp_path) -> None:
    import app.webapp.wake_alarm_automation as engine

    recurring = WakeAlarmEntry(id="daily", time="07:00", days=["mon"])
    one_shot = WakeAlarmEntry(id="once", time="07:00", days=["mon"], date="2026-06-22")
    notified: list = []

    class _FakeNotifier:
        def send_text(self, message: str) -> None:
            notified.append(message)

    monkeypatch.setattr(store, "WAKE_ALARMS_PATH", tmp_path / "wake_alarms.json")
    store.save_wake_alarms([recurring, one_shot])
    monkeypatch.setattr(engine, "build_alarm_notifier", lambda: _FakeNotifier())

    config = engine.WakeAlarmConfig(enabled=True, poll_interval_s=15)
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 7, 0, 10)

    try:
        asyncio.run(engine.tick(config, state, now))
        asyncio.run(engine.tick(config, state, now))  # same tick again — must not re-fire either entry

        assert len(notified) == 2  # one per entry, only on the first tick
        assert state.latch.days == {"daily": "2026-06-22", "once": "2026-06-22"}
        assert {"daily", "once"} <= engine.ringing_alarm_ids()
        # Only the one-shot entry got persisted back disabled; recurring is untouched.
        assert {e.id: e.enabled for e in load_wake_alarms()} == {"daily": True, "once": False}
    finally:
        engine.dismiss_alarm("daily")
        engine.dismiss_alarm("once")


def test_a_one_shot_whose_ring_failed_is_spent_on_the_same_tick(monkeypatch, tmp_path) -> None:
    import app.webapp.wake_alarm_automation as engine

    async def broken(_entry) -> None:
        raise RuntimeError("notify down")

    monkeypatch.setattr(store, "WAKE_ALARMS_PATH", tmp_path / "wake_alarms.json")
    monkeypatch.setattr(engine, "_fire_alarm", broken)
    monkeypatch.setattr("src._schedule_store.home_now", lambda: datetime(2026, 6, 1))
    set_wake_alarms([{"id": "once", "time": "07:00", "date": "2026-06-22"}])
    asyncio.run(
        engine.tick(engine.WakeAlarmConfig(), engine._EngineState(), datetime(2026, 6, 22, 7, 0, 10))
    )
    assert load_wake_alarms()[0].enabled is False


def test_dismiss_alarm_clears_ringing_state(monkeypatch) -> None:
    import app.webapp.wake_alarm_automation as engine

    engine._ringing_alarm_ids.add("some-alarm")
    assert engine.dismiss_alarm("some-alarm") is True
    assert "some-alarm" not in engine.ringing_alarm_ids()
    assert engine.dismiss_alarm("some-alarm") is False


def test_wake_timer_lifecycle() -> None:
    entry = create_timer("Pasta", 300)
    assert entry.seconds == 300
    assert [t.id for t in list_timers()] == [entry.id]

    # Not yet due.
    assert mark_expired(entry.ends_at - 10) == []
    # Due now — transitions once, not again on a repeat call.
    expired = mark_expired(entry.ends_at + 1)
    assert [e.id for e in expired] == [entry.id]
    assert mark_expired(entry.ends_at + 1) == []

    assert cancel_timer(entry.id) is True
    assert cancel_timer(entry.id) is False
    assert list_timers() == []


def test_wake_timer_seconds_are_clamped() -> None:
    entry = create_timer("too long", 999_999_999)
    try:
        assert entry.seconds == 24 * 60 * 60
    finally:
        cancel_timer(entry.id)


# ------------------------------------------------------ spoken-phrase parsing
def _parsed_entry(phrase: str) -> WakeAlarmEntry:
    raw = parse_spoken_alarm(phrase, _NOW)
    assert raw is not None, f"expected a parse for {phrase!r}"
    return clean_entry({**raw, "id": "x"}, "x")


def test_parse_spoken_alarm_time_forms() -> None:
    assert _parsed_entry("7 am").time == "07:00"
    assert _parsed_entry("7 pm").time == "19:00"
    assert _parsed_entry("7 30").time == "07:30"
    assert _parsed_entry("half past six").time == "06:30"
    assert _parsed_entry("quarter to seven").time == "06:45"
    assert _parsed_entry("quarter past 8").time == "08:15"
    assert _parsed_entry("seven thirty").time == "07:30"
    assert _parsed_entry("noon").time == "12:00"
    assert _parsed_entry("17 30").time == "17:30"


def test_parse_spoken_alarm_schedules() -> None:
    assert _parsed_entry("7 am on weekdays").days == ["mon", "tue", "wed", "thu", "fri"]
    assert _parsed_entry("7 on weekends").days == ["sat", "sun"]
    assert _parsed_entry("7 every day").days == list(DAYS)
    assert _parsed_entry("9 on monday").days == ["mon"]
    # unscheduled → every day
    assert _parsed_entry("7 am").days == list(DAYS)


def test_parse_spoken_alarm_one_shot_dates() -> None:
    tomorrow = _parsed_entry("8 tomorrow")
    assert tomorrow.date == "2026-07-02"
    today = _parsed_entry("8 today")
    assert today.date == "2026-07-01"


def test_parse_spoken_alarm_rejects_timeless_phrase() -> None:
    assert parse_spoken_alarm("banana", _NOW) is None
    assert parse_spoken_alarm("", _NOW) is None


def test_next_fire_recurring_and_one_shot() -> None:
    # Wednesday now; a Friday alarm fires this coming Friday.
    friday = WakeAlarmEntry(id="f", time="07:00", days=["fri"])
    assert next_fire(friday, _NOW) == datetime(2026, 7, 3, 7, 0, tzinfo=HOME_TZ)
    # Today at a later hour still counts as today.
    later = WakeAlarmEntry(id="l", time="10:00", days=["wed"])
    assert next_fire(later, _NOW) == datetime(2026, 7, 1, 10, 0, tzinfo=HOME_TZ)
    # A one-shot fires on its own date.
    once = WakeAlarmEntry(id="o", time="05:30", date="2026-08-12")
    assert next_fire(once, _NOW) == datetime(2026, 8, 12, 5, 30, tzinfo=HOME_TZ)


def test_soonest_enabled_picks_earliest_and_skips_disabled() -> None:
    entries = [
        WakeAlarmEntry(id="a", time="10:00", days=["wed"]),  # still upcoming today
        WakeAlarmEntry(id="b", time="06:00", days=["thu"]),  # tomorrow
        WakeAlarmEntry(id="c", enabled=False, time="05:00"),
    ]
    assert soonest_enabled(entries, _NOW).id == "a"  # today 10:00 beats tomorrow 06:00
    assert soonest_enabled([], _NOW) is None
    assert soonest_enabled([entries[2]], _NOW) is None  # all disabled


def test_soonest_enabled_ignores_past_one_shot() -> None:
    entries = [
        WakeAlarmEntry(id="expired", time="05:30", date="2026-06-30"),
        WakeAlarmEntry(id="recurring", time="10:00", days=["wed"]),
        WakeAlarmEntry(id="future", time="08:00", date="2026-07-02"),
    ]

    assert [e.id for e in upcoming(entries, _NOW)] == ["recurring", "future", "expired"]
    assert soonest_enabled(entries, _NOW).id == "recurring"


def test_describe_alarm_phrasing() -> None:
    assert describe_alarm(WakeAlarmEntry(id="x", time="07:00")) == "7 AM every day"
    weekdays = WakeAlarmEntry(id="x", time="07:00", days=["mon", "tue", "wed", "thu", "fri"])
    assert describe_alarm(weekdays) == "7 AM on weekdays"
    assert describe_alarm(WakeAlarmEntry(id="x", time="18:30", days=["sat", "sun"])) == "6:30 PM on weekends"
    assert describe_alarm(WakeAlarmEntry(id="x", time="05:30", date="2026-08-12")) == "5:30 AM on Wednesday August 12"


# ---------------------------------------------- Spanish spoken-phrase parsing (#466)
def _parsed_entry_es(phrase: str) -> WakeAlarmEntry:
    raw = parse_spoken_alarm(phrase, _NOW, lang="es")
    assert raw is not None, f"expected a Spanish parse for {phrase!r}"
    return clean_entry({**raw, "id": "x"}, "x")


def test_parse_spoken_alarm_es_time_forms() -> None:
    assert _parsed_entry_es("las siete de la mañana").time == "07:00"
    assert _parsed_entry_es("las siete de la tarde").time == "19:00"
    assert _parsed_entry_es("las siete y media").time == "07:30"
    assert _parsed_entry_es("las siete y cuarto").time == "07:15"
    assert _parsed_entry_es("las ocho menos cuarto de la tarde").time == "19:45"
    assert _parsed_entry_es("las 7 y 30").time == "07:30"
    assert _parsed_entry_es("mediodía").time == "12:00"
    assert _parsed_entry_es("medianoche").time == "00:00"
    assert _parsed_entry_es("la una de la tarde").time == "13:00"


def test_parse_spoken_alarm_es_is_accent_tolerant() -> None:
    # Whisper may drop accents/ñ — both forms must land on the same time/date.
    assert _parsed_entry_es("las siete de la manana").time == "07:00"
    assert _parsed_entry_es("mediodia").time == "12:00"


def test_parse_spoken_alarm_es_schedules() -> None:
    assert _parsed_entry_es("las 7 entre semana").days == ["mon", "tue", "wed", "thu", "fri"]
    assert _parsed_entry_es("las 7 los fines de semana").days == ["sat", "sun"]
    assert _parsed_entry_es("las 7 todos los días").days == list(DAYS)
    assert _parsed_entry_es("las 9 los lunes").days == ["mon"]
    assert _parsed_entry_es("las 7 de la mañana").days == list(DAYS)  # unscheduled → daily


def test_parse_spoken_alarm_es_one_shot_dates() -> None:
    # "de la mañana" is an am-marker, NOT tomorrow; a standalone "mañana" is.
    morning = _parsed_entry_es("las ocho de la mañana")
    assert morning.date is None and morning.time == "08:00"
    tomorrow = _parsed_entry_es("mañana a mediodía")
    assert tomorrow.date == "2026-07-02" and tomorrow.time == "12:00"
    today = _parsed_entry_es("hoy a las ocho")
    assert today.date == "2026-07-01"


def test_parse_spoken_alarm_es_rejects_timeless_phrase() -> None:
    assert parse_spoken_alarm("plátano", _NOW, lang="es") is None
    assert parse_spoken_alarm("", _NOW, lang="es") is None


def test_describe_alarm_es_phrasing() -> None:
    assert describe_alarm(WakeAlarmEntry(id="x", time="07:00"), lang="es") == "las 7 de la mañana todos los días"
    weekdays = WakeAlarmEntry(id="x", time="07:30", days=["mon", "tue", "wed", "thu", "fri"])
    assert describe_alarm(weekdays, lang="es") == "las 7 y media de la mañana entre semana"
    weekend = WakeAlarmEntry(id="x", time="22:00", days=["sat", "sun"])
    assert describe_alarm(weekend, lang="es") == "las 10 de la noche los fines de semana"
    # 19:45 → "menos cuarto" of the following hour, day-part from the real hour.
    assert describe_alarm(WakeAlarmEntry(id="x", time="19:45"), lang="es") == "las 8 menos cuarto de la tarde todos los días"
    one_shot = WakeAlarmEntry(id="x", time="12:00", date="2026-07-02")
    assert describe_alarm(one_shot, lang="es") == "las 12 del mediodía el jueves 2 de julio"

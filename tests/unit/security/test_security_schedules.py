from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from src._schedule_store import DAYS, due_occurrence
from src.security import security_schedules as store
from src.security.security_schedules import (
    SecurityScheduleEntry,
    load_security_schedules,
    set_security_schedules,
)


def test_security_schedule_store_normalizes_and_persists(tmp_path) -> None:
    path = tmp_path / "security_schedules.json"

    entries = set_security_schedules(
        [
            {
                "id": " weeknight full ",
                "enabled": True,
                "time": "9pm",
                "days": ["MON", "fri", "bad"],
                "action": "perimeter",
            },
            {
                "id": "",
                "enabled": False,
                "time": "07:15",
                "days": [],
                "action": "unknown",
            },
        ],
        path=path,
    )

    assert entries[0].id == "weeknight-full"
    assert entries[0].time == "21:00"
    assert entries[0].days == ["mon", "fri"]
    assert entries[0].action == "perimeter"
    assert entries[1].id == "schedule-2"
    assert entries[1].enabled is False
    assert entries[1].days == list(DAYS)
    assert entries[1].action == "arm"
    assert load_security_schedules(path=path) == entries


def test_entry_stored_without_a_date_loads_as_recurring(tmp_path) -> None:
    path = tmp_path / "security_schedules.json"
    path.write_text(
        '[{"id": "n", "enabled": true, "time": "23:00", "days": ["sat"], "action": "arm"}]',
        encoding="utf-8",
    )
    assert load_security_schedules(path=path) == [
        SecurityScheduleEntry(id="n", time="23:00", days=["sat"], action="arm", date=None)
    ]


def test_security_schedule_stays_due_all_day_and_looks_back_past_midnight() -> None:
    import app.webapp.security_automation as engine

    def due(entry: SecurityScheduleEntry, *when: int):
        return due_occurrence(entry, datetime(*when), engine.FIRE_LATCH_POLICY, 120)

    night = SecurityScheduleEntry(id="night", time="21:00", days=["mon", "tue"])
    assert due(night, 2026, 6, 22, 20, 59, 59) is None
    assert due(night, 2026, 6, 22, 21, 0, 30) == "2026-06-22"
    assert due(night, 2026, 6, 22, 23, 59, 0) == "2026-06-22"
    assert due(night, 2026, 6, 24, 21, 0, 30) is None  # Wednesday

    bedtime = SecurityScheduleEntry(id="bedtime", time="23:59", days=["fri"])
    assert due(bedtime, 2026, 7, 4, 0, 0, 30) == "2026-07-03"
    assert due(bedtime, 2026, 7, 4, 0, 1, 1) is None


class _FakeState:
    """Minimal stand-in for ``SecurityState`` - only ``mode`` is read by
    ``action_took_effect``."""

    def __init__(self, mode: str) -> None:
        self.mode = mode


def _wire_engine(monkeypatch, entries, fake_confirm, panel_mode: str):
    """Point the schedule engine at ``entries``, a panel reading ``panel_mode``
    and ``fake_confirm``; returns the engine config and the list that collects
    what it records. Nothing reaches RISCO, Telegram or the real action log."""

    import app.webapp.security_automation as engine

    recorded: list[dict] = []

    async def fake_fetch() -> object:
        return _FakeState(panel_mode)

    async def fake_record_alarm_action(**kw) -> None:
        recorded.append(kw)

    monkeypatch.setattr(engine, "load_security_schedules", lambda: entries)
    monkeypatch.setattr(engine, "fetch_security_state", fake_fetch)
    monkeypatch.setattr(engine, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(engine, "record_alarm_action", fake_record_alarm_action)
    return engine.SecurityScheduleConfig(enabled=True, poll_interval_s=60), recorded


@pytest.mark.parametrize(
    ("utc_instant", "local_day"),
    [
        # 05:00:30 Europe/Madrid on each side of the Oct 2026 and Mar 2027 changes.
        (datetime(2026, 10, 24, 3, 0, 30, tzinfo=timezone.utc), "2026-10-24"),
        (datetime(2026, 10, 26, 4, 0, 30, tzinfo=timezone.utc), "2026-10-26"),
        (datetime(2027, 3, 27, 4, 0, 30, tzinfo=timezone.utc), "2027-03-27"),
        (datetime(2027, 3, 29, 3, 0, 30, tzinfo=timezone.utc), "2027-03-29"),
    ],
)
def test_security_schedule_tick_fires_at_local_wall_time_across_dst(
    monkeypatch, utc_instant: datetime, local_day: str
) -> None:
    """A 05:00 schedule fires at 05:00 Europe/Madrid whatever the season, and
    not an hour earlier, whichever zone the clock instant is expressed in."""

    import app.webapp.security_automation as engine

    calls: list[str] = []
    entries = [SecurityScheduleEntry(id="unset", time="05:00", days=list(DAYS), action="disarm")]

    async def fake_confirm(action: str) -> object:
        calls.append(action)
        return _FakeState("disarmed")

    config, _ = _wire_engine(monkeypatch, entries, fake_confirm, "armed")

    one_hour_early = engine._EngineState()
    asyncio.run(engine.tick(config, one_hour_early, utc_instant - timedelta(hours=1)))
    assert calls == []

    state = engine._EngineState()
    asyncio.run(engine.tick(config, state, utc_instant))
    assert calls == ["disarm"]
    assert state.latch.days == {"unset": local_day}


def test_security_schedule_tick_fires_once_and_logs_failures(monkeypatch) -> None:
    """The retry/backoff mechanics of confirming an action now live in
    ``confirm_alarm_action`` (shared with presence) and are covered in
    ``tests/unit/security/test_alarm_notify.py``. Here ``confirm_alarm_action`` is faked
    directly - this test is about tick()'s own day-based fire/retry bookkeeping."""

    import app.webapp.security_automation as engine

    calls: list[str] = []
    entries = [
        SecurityScheduleEntry(id="ok", time="21:00", days=["mon"], action="arm"),
        SecurityScheduleEntry(id="bad", time="21:00", days=["mon"], action="disarm"),
    ]

    async def fake_confirm(action: str) -> object:
        calls.append(action)
        if action == "disarm":
            raise engine.RiscoCommandError("panel down")
        return _FakeState("armed")

    # Neither "arm" nor "disarm" is already satisfied by this mode, so both
    # entries fall through to confirm_alarm_action (#676).
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "perimeter")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 21, 0, 10)

    asyncio.run(engine.tick(config, state, now))
    asyncio.run(engine.tick(config, state, now))

    assert calls == ["arm", "disarm", "disarm"]
    assert state.latch.days == {"ok": "2026-06-22"}
    # Both schedule entries record their outcome; "bad" fires twice (tick retries failed entries).
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert ("schedule", "arm", "ok") in outcomes
    assert outcomes.count(("schedule", "disarm", "error")) == 2


def test_security_schedule_tick_alerts_after_confirm_exhausts_retries(monkeypatch) -> None:
    """Once ``confirm_alarm_action`` gives up (a persistent mismatch, retried
    and still unconfirmed), ``_apply_schedule`` alerts and must not mark the
    schedule as fired so tick() retries it on its own next poll."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="arm-fails", time="21:00", days=["mon"], action="arm"),
    ]

    async def fake_confirm(action: str) -> object:
        raise engine.RiscoCommandError(f"panel read back 'disarmed' after {action}, not the expected state")

    # not "armed" - the arm request is not yet satisfied
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "disarmed")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 21, 0, 10)

    asyncio.run(engine.tick(config, state, now))

    assert state.latch.days == {}
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes == [("schedule", "arm", "error")]
    assert recorded[0]["dedupe_key"] == "schedule:arm-fails"


def test_security_schedule_tick_alerts_on_missing_credentials(monkeypatch) -> None:
    """Issue #610: a RiscoConfigError (missing RISCO_USERNAME/PASSWORD/PIN)
    must alert + log like any other automatic-action failure, and must not
    mark the schedule as fired so tick() retries it on its own next poll."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="no-creds", time="05:00", days=["mon"], action="disarm"),
    ]

    async def fake_confirm(action: str) -> object:
        raise engine.RiscoConfigError(
            "Missing credentials. Copy .env.example to .env and set "
            "RISCO_USERNAME, RISCO_PASSWORD and RISCO_PIN "
            "(your RISCO Cloud login and panel PIN)."
        )

    # not "disarmed" - the disarm request is not yet satisfied
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "armed")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 5, 0, 10)

    asyncio.run(engine.tick(config, state, now))

    assert state.latch.days == {}
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes == [("schedule", "disarm", "error")]
    assert "Missing credentials" in recorded[0]["error"]
    assert recorded[0]["dedupe_key"] == "schedule:no-creds"


def test_security_schedule_tick_retries_failed_entry_hours_later_same_day(monkeypatch) -> None:
    """#527: a schedule that fails right after its fire time must not be
    abandoned until tomorrow — it should still fire successfully hours later
    the same day, once whatever was wrong (a transient RISCO outage) clears."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="flaky", time="05:00", days=["mon"], action="disarm"),
    ]
    outcomes = iter(["fail", "ok"])

    async def fake_confirm(action: str) -> object:
        if next(outcomes) == "fail":
            raise engine.RiscoCommandError("panel read back 'perimeter' after disarm, not the expected state")
        return _FakeState("disarmed")

    # not "disarmed" - the disarm request is not yet satisfied
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "armed")
    state = engine._EngineState()

    # First attempt, right at the fire time, fails.
    asyncio.run(engine.tick(config, state, datetime(2026, 6, 22, 5, 4, 0)))
    assert state.latch.days == {}

    # Hours later, well past the old ~120s grace window, it succeeds.
    asyncio.run(engine.tick(config, state, datetime(2026, 6, 22, 11, 0, 0)))
    assert state.latch.days == {"flaky": "2026-06-22"}

    outcomes_seen = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes_seen == [
        ("schedule", "disarm", "error"),
        ("schedule", "disarm", "ok"),
    ]

    # A third tick the same day must not re-apply the now-succeeded schedule.
    asyncio.run(engine.tick(config, state, datetime(2026, 6, 22, 15, 0, 0)))
    assert len(recorded) == 2


def test_security_schedule_last_fire_day_survives_restart(monkeypatch) -> None:
    """#540: a restart after a schedule's fire time must not refire it the
    same day. ``due_occurrence()`` deliberately stays true for the rest of the
    day (#527, for same-process retry after a failed confirm), so the guard
    against a *second* fire has to survive the process going away - a fresh
    ``_EngineState`` reloaded from disk, simulating a tray/webapp restart,
    must recall that today's fire already happened."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="perimeter-21", time="21:00", days=["mon"], action="perimeter"),
    ]

    async def fake_confirm(action: str) -> object:
        return _FakeState("perimeter")

    # not armed-enough yet - the perimeter request is not satisfied
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "disarmed")
    now = datetime(2026, 6, 22, 21, 0, 10)

    # First process: the schedule fires and its fire state is persisted.
    state = engine._EngineState()
    asyncio.run(engine.tick(config, state, now))
    assert state.latch.days == {"perimeter-21": "2026-06-22"}
    assert len(recorded) == 1

    # Restart: a brand-new process reloads state from disk instead of
    # starting with an empty dict, then polls again later the same day.
    restarted_state = engine._EngineState()
    assert restarted_state.latch.days == {"perimeter-21": "2026-06-22"}

    later_same_day = datetime(2026, 6, 22, 21, 6, 40)
    asyncio.run(engine.tick(config, restarted_state, later_same_day))

    # Still due per due_occurrence() (#527), but must not have fired again.
    assert len(recorded) == 1


def test_security_schedule_tick_confirms_disarm_success(monkeypatch) -> None:
    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="disarm-ok", time="21:00", days=["mon"], action="disarm"),
    ]

    async def fake_confirm(action: str) -> object:
        return _FakeState("disarmed")

    # not "disarmed" - the disarm request is not yet satisfied
    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "armed")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 21, 0, 10)

    asyncio.run(engine.tick(config, state, now))

    assert state.latch.days == {"disarm-ok": "2026-06-22"}
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes == [("schedule", "disarm", "ok")]


def test_security_schedule_tick_skips_already_satisfied_arm(monkeypatch) -> None:
    """#676: an armed panel must not be re-armed (and must not error) just
    because the schedule fired - the goal is already met."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="night", time="23:00", days=["mon"], action="perimeter"),
    ]

    async def fake_confirm(action: str) -> object:
        raise AssertionError("confirm_alarm_action must not be called when already satisfied")

    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "armed")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 23, 0, 10)

    asyncio.run(engine.tick(config, state, now))

    assert state.latch.days == {"night": "2026-06-22"}
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes == [("schedule", "perimeter", "already")]


def test_security_schedule_tick_skips_already_satisfied_disarm(monkeypatch) -> None:
    """#676: a disarmed panel must not be re-disarmed (and must not error) -
    it reads as a reminder, not a failure."""

    import app.webapp.security_automation as engine

    entries = [
        SecurityScheduleEntry(id="morning", time="05:00", days=["mon"], action="disarm"),
    ]

    async def fake_confirm(action: str) -> object:
        raise AssertionError("confirm_alarm_action must not be called when already satisfied")

    config, recorded = _wire_engine(monkeypatch, entries, fake_confirm, "disarmed")
    state = engine._EngineState()
    now = datetime(2026, 6, 22, 5, 0, 10)

    asyncio.run(engine.tick(config, state, now))

    assert state.latch.days == {"morning": "2026-06-22"}
    outcomes = [(r["source"], r["action"], r["outcome"]) for r in recorded]
    assert outcomes == [("schedule", "disarm", "already")]


@pytest.fixture
def fired(monkeypatch, tmp_path):
    """The real store in a temp file, with the apply boundary recorded."""
    import app.webapp.security_automation as engine

    calls: list[str] = []

    async def apply(entry: SecurityScheduleEntry) -> None:
        calls.append(entry.id)
        if calls[:1] == ["flaky"] and len(calls) == 1:
            raise engine.RiscoCommandError("panel down")

    monkeypatch.setattr(store, "SCHEDULES_PATH", tmp_path / "security_schedules.json")
    monkeypatch.setattr(engine, "_apply_schedule", apply)
    # Saves are judged before the dated runs below, so none of them is late.
    monkeypatch.setattr("src._schedule_store.home_now", lambda: datetime(2026, 6, 1))
    return calls


def _run_ticks(*instants: datetime):
    import app.webapp.security_automation as engine

    state = engine._EngineState()
    for now in instants:
        asyncio.run(engine.tick(engine.SecurityScheduleConfig(), state, now))


def test_one_off_fires_on_its_date_then_switches_itself_off(fired) -> None:
    set_security_schedules([
        {"id": "once", "time": "21:00", "date": "2026-06-22", "days": ["sun"]},
        {"id": "nightly", "time": "23:00"},
    ])
    _run_ticks(datetime(2026, 6, 21, 21, 0, 10))
    assert fired == []
    _run_ticks(datetime(2026, 6, 22, 21, 0, 10), datetime(2026, 6, 22, 21, 5, 0))
    assert fired == ["once"]
    assert [e.enabled for e in load_security_schedules()] == [False, True]


def test_failed_one_off_keeps_retrying_that_day_before_it_is_spent(fired) -> None:
    set_security_schedules([{"id": "flaky", "time": "21:00", "date": "2026-06-22"}])
    _run_ticks(datetime(2026, 6, 22, 21, 0, 10))
    assert load_security_schedules()[0].enabled is True
    _run_ticks(datetime(2026, 6, 22, 22, 30, 0))
    assert fired == ["flaky", "flaky"]
    assert load_security_schedules()[0].enabled is False


def test_run_just_before_midnight_fires_once_and_never_spends_the_next_day(fired) -> None:
    set_security_schedules([{"id": "late", "time": "23:59"}])
    _run_ticks(datetime(2026, 6, 22, 23, 59, 10), datetime(2026, 6, 23, 0, 0, 30))
    assert fired == ["late"]
    _run_ticks(datetime(2026, 6, 23, 23, 59, 10))
    assert fired == ["late", "late"]

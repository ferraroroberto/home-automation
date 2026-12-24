"""Blinds following the automatic alarm (issue #875).

The decision, the daytime rule and :func:`follow_alarm` are exercised with a
fake ``move_blinds``; no real blind, schedule file or location file is read.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.webapp import blind_schedules as engine
from src.devices.tuya import blind_automation as B

# 2026-10-05 is a Monday.
MONDAY = datetime(2026, 10, 5)


def _entry(time: str, action: str, days=None, enabled: bool = True) -> B.BlindScheduleEntry:
    return B.BlindScheduleEntry(id=f"{action}-{time}", time=time, action=action,
                                days=days, enabled=enabled)


# ---------------------------------------------------------------- decision
@pytest.mark.parametrize(
    "kind, action, enabled, daytime, expected",
    [
        ("arm", "arm", True, None, "close"),        # everyone left, full arm
        ("arm", "perimeter", True, None, None),     # kids-home override: blinds stay up
        ("arm", "partial", True, None, None),
        ("disarm", "disarm", True, True, "open"),   # first arrival in daytime
        ("disarm", "disarm", True, False, None),    # arrival at night
        ("disarm", "disarm", True, None, None),     # daytime unknown: leave them
        ("arm", "arm", False, None, None),          # pairing off
        ("disarm", "disarm", False, True, None),
        ("skip_arm", "skip", True, True, None),       # no command sent: blinds stay put
    ],
)
def test_alarm_blind_action(kind, action, enabled, daytime, expected) -> None:
    assert B.alarm_blind_action(kind, action, enabled=enabled, daytime=daytime)[0] == expected


# ---------------------------------------------------------------- daytime
def test_schedule_day_window_is_earliest_up_to_latest_down() -> None:
    entries = [
        _entry("08:30", "open", ["mon"]),
        _entry("07:00", "open", ["sat", "sun"]),     # another weekday
        _entry("10:00", "open", ["mon"]),
        _entry("21:30", "close", ["mon"]),
        _entry("19:00", "close", ["mon"]),
        _entry("06:00", "open", ["mon"], enabled=False),
    ]
    assert B.schedule_day_window(entries, "mon") == ("08:30", "21:30")
    assert B.schedule_day_window(entries, "sat") is None  # no Down on Saturday
    # A one-off is an exception to the day, never its edge.
    once = B.BlindScheduleEntry(id="once", time="14:00", date="2026-10-10", action="close")
    assert B.schedule_day_window([*entries, once], "mon") == ("08:30", "21:30")
    assert B.schedule_day_window([*entries, once], "sat") is None
    assert B.schedule_day_window([_entry("22:00", "open"), _entry("07:00", "close")], "mon") is None


def test_is_daytime_uses_the_schedule_then_the_sun() -> None:
    entries = [_entry("08:00", "open"), _entry("21:00", "close")]
    assert B.is_daytime(MONDAY.replace(hour=12), entries, -30.0)[0] is True  # schedule wins
    assert B.is_daytime(MONDAY.replace(hour=23), entries, 30.0)[0] is False
    assert B.is_daytime(MONDAY.replace(hour=12), [], 12.0)[0] is True        # sun fallback
    assert B.is_daytime(MONDAY.replace(hour=23), [], -10.0)[0] is False
    assert B.is_daytime(MONDAY.replace(hour=12), [], None)[0] is None        # unknown


def test_prefs_default_off_and_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "blind_alarm.json"
    assert B.load_blind_alarm_prefs(path).follow_alarm is False
    B.save_blind_alarm_prefs(B.BlindAlarmPrefs(follow_alarm=True), path)
    assert B.load_blind_alarm_prefs(path).follow_alarm is True


def test_committed_sample_is_off() -> None:
    sample = Path(__file__).resolve().parents[2] / "config" / "blind_alarm.sample.json"
    assert B.load_blind_alarm_prefs(sample).follow_alarm is False


# ------------------------------------------------------------ follow_alarm
@pytest.fixture
def house(monkeypatch: pytest.MonkeyPatch):
    state = SimpleNamespace(enabled=True, moves=[], schedule=[], sun=20.0, boom=False)

    async def _move(action, device_ids=None):
        if state.boom:
            raise RuntimeError("LAN on fire")
        state.moves.append(action)
        return [B.BlindOutcome(device_id="blind-1", ok=True)]

    monkeypatch.setattr(engine, "move_blinds", _move)
    monkeypatch.setattr(engine, "load_blind_alarm_prefs",
                        lambda: B.BlindAlarmPrefs(follow_alarm=state.enabled))
    monkeypatch.setattr(engine, "load_blind_schedules", lambda: state.schedule)
    monkeypatch.setattr(engine, "_sun_elevation_now", lambda: state.sun)
    monkeypatch.setattr(engine, "_record_event", lambda *a, **k: None)
    return state


def _follow(kind: str, action: str, hour: int = 12):
    return asyncio.run(engine.follow_alarm(kind, action, now=MONDAY.replace(hour=hour)))


def test_full_arm_lowers_every_blind(house) -> None:
    assert _follow("arm", "arm") == "close"
    assert house.moves == ["close"]


def test_kids_home_perimeter_arm_leaves_blinds_up(house) -> None:
    assert _follow("arm", "perimeter") is None
    assert house.moves == []


def test_daytime_disarm_raises_and_night_disarm_does_not(house) -> None:
    house.schedule = [_entry("08:00", "open"), _entry("21:00", "close")]
    assert _follow("disarm", "disarm", hour=12) == "open"
    assert _follow("disarm", "disarm", hour=23) is None
    assert house.moves == ["open"]


def test_pairing_off_moves_nothing(house) -> None:
    house.enabled = False
    assert _follow("arm", "arm") is None
    assert _follow("disarm", "disarm") is None
    assert house.moves == []


def test_a_blind_failure_never_raises_into_the_alarm_path(house) -> None:
    house.boom = True
    assert _follow("arm", "arm") is None  # swallowed and logged, not raised


# ------------------------------------- manual disarm (phone shortcut, PWA tap)
@pytest.fixture
def manual_panel(house, monkeypatch: pytest.MonkeyPatch):
    """The manual alarm path over a fake panel; blinds are the real engine's."""
    import app.webapp.alarm_notify as alarm_notify

    house.panel_fails = False
    # No schedule day window, so the sun decides: 20 deg is day, -10 is night.
    house.schedule = []

    async def _control(action: str):
        if house.panel_fails:
            raise RuntimeError("panel did not confirm")
        return SimpleNamespace(mode="disarmed" if action == "disarm" else "armed")

    async def _record(**_kwargs) -> None:
        return None

    monkeypatch.setattr(alarm_notify, "control_system", _control)
    monkeypatch.setattr(alarm_notify, "note_manual_alarm_action", lambda _a: None)
    monkeypatch.setattr(alarm_notify, "record_alarm_action", _record)
    return house


def _manual(action: str):
    import app.webapp.alarm_notify as alarm_notify

    return asyncio.run(alarm_notify.perform_manual_alarm_action(action, "webapp"))


def test_manual_disarm_in_daytime_raises_the_blinds(manual_panel, caplog) -> None:
    with caplog.at_level("INFO"):
        _manual("disarm")
    assert manual_panel.moves == ["open"]
    sent = [r.getMessage() for r in caplog.records if "Blinds open after alarm" in r.getMessage()]
    assert len(sent) == 1 and "manual" in sent[0]


def test_manual_disarm_at_night_leaves_the_blinds(manual_panel) -> None:
    manual_panel.sun = -10.0
    _manual("disarm")
    assert manual_panel.moves == []


def test_manual_disarm_with_pairing_off_leaves_the_blinds(manual_panel) -> None:
    manual_panel.enabled = False
    _manual("disarm")
    assert manual_panel.moves == []


def test_a_failed_manual_disarm_moves_nothing(manual_panel) -> None:
    manual_panel.panel_fails = True
    with pytest.raises(RuntimeError):
        _manual("disarm")
    assert manual_panel.moves == []


def test_a_manual_arm_does_not_move_the_blinds(manual_panel) -> None:
    _manual("arm")
    assert manual_panel.moves == []

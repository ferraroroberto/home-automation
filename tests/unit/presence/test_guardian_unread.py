"""An automatic arm waits while the guardian's Find My read is not established.

Every test drives the real ``tick()`` over the real engine and a tmp state
store, with a stubbed clock and Find My cache. No panel command leaves the test:
``confirm_alarm_action`` is a recorder.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

import app.webapp.presence_automation as PA
import src.presence.presence_engine as P
from app.webapp.presence_refresher import PresenceDiagnosticsCache
from src.presence.presence_client import PresenceEntity

_LEFT = datetime(2026, 1, 10, 10, 0, tzinfo=timezone.utc)
_BOOT = _LEFT + timedelta(minutes=39)


class _Security:
    mode = "disarmed"
    ongoing_alarm = False
    memory_alarm = False
    ac_lost = False


def _guardian(*, at_home, last_seen, entity_id="dev-g") -> PresenceEntity:
    return PresenceEntity(
        entity_id=entity_id,
        name="Guardian",
        model=None,
        device_class=None,
        latitude=None,
        longitude=None,
        horizontal_accuracy_m=None,
        last_seen=last_seen,
        battery_level_pct=None,
        battery_status=None,
        at_home=at_home,
    )


class _House:
    """The stubbed world one test moves around: clock, cache, sent messages."""

    def __init__(self) -> None:
        self.now = _BOOT
        self.cache = PresenceDiagnosticsCache(entities=[])
        self.armed: list[str] = []
        self.notified: list[str] = []
        self.trigger: list[str] = []
        self.delivers = True

    def read(self, *entities: PresenceEntity, reason: str = "ok") -> None:
        self.cache = PresenceDiagnosticsCache(
            entities=list(entities), refreshed_at=self.now, available=reason == "ok",
            reason=reason,
        )

    def tick(self, after: timedelta = timedelta()) -> None:
        self.now += after
        asyncio.run(PA.tick())


@pytest.fixture
def house(monkeypatch, tmp_path) -> _House:
    """A fresh process: people restored as away past grace, cache never filled."""

    world = _House()
    state = tmp_path / "presence_state.json"
    left = _LEFT.isoformat()
    record = {"state": "away", "updated_at": left, "state_since": left}
    state.write_text(json.dumps({"people": {"p1": record, "p2": record}}), encoding="utf-8")
    monkeypatch.setattr(P, "STATE_PATH", state)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return world.now

    async def noop(*a, **k):
        return None

    async def fetch_security_state():
        return _Security()

    async def confirm(action):
        world.armed.append(action)

        class _State:
            mode = "armed"

        return _State()

    async def notify(text, *, label):
        world.notified.append(text)
        return world.delivers

    monkeypatch.setattr(PA, "datetime", _Clock)
    monkeypatch.setattr(PA, "fetch_security_state", fetch_security_state)
    for name in (
        "check_security_transitions", "_sync_missing_block_diagnostic",
        "record_alarm_action", "follow_alarm",
    ):
        monkeypatch.setattr(PA, name, noop)
    for name in ("consider_security_read", "consider_security_override", "send_push"):
        monkeypatch.setattr(PA, name, lambda *a, **k: None)
    monkeypatch.setattr(PA, "remember_known_people", lambda ids: tuple(ids))
    monkeypatch.setattr(PA, "confirm_alarm_action", confirm)
    monkeypatch.setattr(PA, "notify_best_effort", notify)
    monkeypatch.setattr(PA, "append_trigger_log", lambda e: world.trigger.append(e["outcome"]))
    monkeypatch.setattr(PA, "load_presence_display_names", lambda: {})
    monkeypatch.setattr(PA, "load_automation_config", lambda: P.PresenceAutomationConfig(
        auto_arm_enabled=True, auto_disarm_enabled=True, arm_away_after_s=60,
    ))
    monkeypatch.setattr(
        PA, "_load_guardian_home_config", lambda: PA.GuardianHomeConfig(names=("Guardian",))
    )
    monkeypatch.setattr(PA, "get_cache", lambda: world.cache)
    if hasattr(PA, "_UNREAD_WAIT"):
        monkeypatch.setattr(PA, "_UNREAD_WAIT", PA._UnreadWait())
    return world


def test_the_first_tick_after_a_restart_does_not_arm_on_an_empty_cache(house) -> None:
    house.tick()

    assert house.armed == []


def test_a_read_showing_the_guardian_home_becomes_the_hold(house) -> None:
    house.tick()
    house.read(_guardian(at_home=True, last_seen=house.now))
    house.tick(timedelta(seconds=10))

    assert house.armed == []
    assert house.trigger[-1] == "held"


def test_a_read_showing_the_guardian_away_arms(house) -> None:
    house.tick()
    assert house.armed == []
    house.read(_guardian(at_home=False, last_seen=house.now))
    house.tick(timedelta(seconds=10))

    assert house.armed == ["arm"]


def test_a_hold_from_before_the_restart_survives_it_without_a_second_notice(house) -> None:
    house.read(_guardian(at_home=True, last_seen=house.now))
    house.tick()
    assert len(house.notified) == 1

    house.cache = PresenceDiagnosticsCache(entities=[])
    house.tick(timedelta(minutes=5))
    house.read(_guardian(at_home=True, last_seen=house.now))
    house.tick(timedelta(seconds=10))

    assert house.armed == []
    assert len(house.notified) == 1


@pytest.mark.parametrize("reason", ["error", "2fa_required", "partial"])
def test_a_failed_fetch_is_unread_not_away(house, reason) -> None:
    house.read(reason=reason)
    house.tick()

    assert house.armed == []


def test_a_guardian_entity_with_no_location_yet_is_unread(house) -> None:
    house.read(_guardian(at_home=None, last_seen=None))
    house.tick()

    assert house.armed == []


def test_unread_past_the_bound_notifies_once_and_never_arms(house) -> None:
    house.tick()
    house.tick(timedelta(seconds=PA._GUARDIAN_READ_WAIT_S_DEFAULT - 1))
    assert house.notified == []

    house.tick(timedelta(seconds=1))
    house.tick(timedelta(hours=2))

    assert house.armed == []
    assert len(house.notified) == 1
    assert "not armed" in house.notified[0]


def test_an_undelivered_notice_is_retried_after_the_cooldown(house) -> None:
    house.delivers = False
    house.tick()
    house.tick(timedelta(seconds=PA._GUARDIAN_READ_WAIT_S_DEFAULT))
    house.tick(timedelta(seconds=10))
    assert len(house.notified) == 1

    house.delivers = True
    house.tick(timedelta(seconds=PA._UNREAD_NOTICE_RETRY_S))
    house.tick(timedelta(hours=1))

    assert len(house.notified) == 2


def test_a_late_read_still_arms_after_the_notice(house) -> None:
    house.tick()
    house.tick(timedelta(seconds=PA._GUARDIAN_READ_WAIT_S_DEFAULT))
    house.read(_guardian(at_home=False, last_seen=house.now))
    house.tick(timedelta(seconds=10))

    assert house.armed == ["arm"]


def test_the_wait_is_logged_once(house, caplog) -> None:
    with caplog.at_level(logging.INFO, logger=PA.__name__):
        house.tick()
        house.tick(timedelta(seconds=10))

    deferred = [r for r in caplog.records if "arm deferred" in r.getMessage()]
    assert len(deferred) == 1


def test_no_configured_guardian_arms_on_an_empty_cache(house, monkeypatch) -> None:
    monkeypatch.setattr(PA, "_load_guardian_home_config", lambda: PA.GuardianHomeConfig())
    house.tick()

    assert house.armed == ["arm"]


def test_a_stale_guardian_fix_still_arms(house) -> None:
    house.read(_guardian(at_home=True, last_seen=house.now - timedelta(days=2)))
    house.tick()

    assert house.armed == ["arm"]


def _read_without_guardian(house: _House) -> None:
    house.read()


def _read_with_two_guardians(house: _House) -> None:
    house.read(
        _guardian(at_home=False, last_seen=house.now),
        _guardian(at_home=False, last_seen=house.now, entity_id="dev-g2"),
    )


@pytest.mark.parametrize(
    ("fill", "log_reason", "notice"),
    [
        (_read_without_guardian, "missing", "was not found in Find My"),
        (_read_with_two_guardians, "ambiguous", "more than one Find My device"),
    ],
)
def test_a_complete_read_without_one_guardian_match_defers_and_says_why(
    house, caplog, fill, log_reason, notice
) -> None:
    fill(house)
    with caplog.at_level(logging.INFO, logger=PA.__name__):
        house.tick()
        house.tick(timedelta(seconds=10))

    assert house.armed == []
    assert house.trigger == ["deferred"]
    deferred = [r.getMessage() for r in caplog.records if "arm deferred" in r.getMessage()]
    assert len(deferred) == 1
    assert log_reason in deferred[0]

    house.tick(timedelta(seconds=PA._GUARDIAN_READ_WAIT_S_DEFAULT))
    house.tick(timedelta(hours=2))

    assert house.armed == []
    assert len(house.notified) == 1
    assert notice in house.notified[0]
    assert "not armed" in house.notified[0]


def test_a_missing_guardian_found_again_as_away_arms(house) -> None:
    _read_without_guardian(house)
    house.tick()
    assert house.armed == []
    house.read(_guardian(at_home=False, last_seen=house.now))
    house.tick(timedelta(seconds=10))

    assert house.armed == ["arm"]


def test_a_read_that_turns_out_to_lack_the_guardian_keeps_the_first_deadline(
    house, caplog
) -> None:
    with caplog.at_level(logging.INFO, logger=PA.__name__):
        house.tick()
        _read_without_guardian(house)
        house.tick(timedelta(seconds=PA._GUARDIAN_READ_WAIT_S_DEFAULT))

    deferred = [r.getMessage() for r in caplog.records if "arm deferred" in r.getMessage()]
    assert ["unread" in deferred[0], "missing" in deferred[1]] == [True, True]
    assert house.trigger == ["deferred", "not armed"]
    assert "was not found in Find My" in house.notified[0]

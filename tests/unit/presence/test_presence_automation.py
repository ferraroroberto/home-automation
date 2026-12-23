"""Unit tests for app.webapp.presence_automation.tick()'s arm/disarm apply path.

Covers routing the presence-triggered arm/disarm through the shared
``confirm_alarm_action`` retry helper (issue #390) - this is the actual gap
that caused a real false alarm: RISCO's WebUI call rejected a presence-
triggered "arm", but the panel confirmed armed shortly after, and this path
had zero retry/backoff before alerting (issue #388 only covered the schedule
engine). The retry/backoff mechanics themselves are covered in
``tests/unit/security/test_alarm_notify.py``; these tests only confirm tick() routes
through the shared helper instead of calling ``control_system`` directly.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import app.webapp.presence_automation as PA
from src.presence.presence_blocks import ArmBlockObservation
from src.presence.presence_engine import PresenceDecision
from src.security.risco_client import RiscoCommandError
from tests._loop_probe import BLOCK_S, run_watching_the_loop


class _FakeSecurity:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.ongoing_alarm = False
        self.memory_alarm = False
        self.ac_lost = False


class _FakeConfirmState:
    def __init__(self, mode: str) -> None:
        self.mode = mode


class _Config:
    auto_arm_enabled = True
    auto_disarm_enabled = True
    arm_block_notify_after_s = 900


_DECISION = PresenceDecision(
    kind="arm",
    action="arm",
    key="arm:2026-07-06T15:00:00+00:00",
    reason="everyone away past grace",
    transition_at=datetime(2026, 7, 6, 15, 0, tzinfo=timezone.utc),
)


_FOLLOWED: list[tuple] = []


async def _record_follow_alarm(kind: str, action: str):
    _FOLLOWED.append((kind, action))
    return None


def _wire_common(monkeypatch) -> None:
    async def fake_fetch_security_state() -> _FakeSecurity:
        return _FakeSecurity("disarmed")

    async def fake_check_security_transitions(**kw) -> None:
        pass

    monkeypatch.setattr(PA, "fetch_security_state", fake_fetch_security_state)
    monkeypatch.setattr(PA, "check_security_transitions", fake_check_security_transitions)
    monkeypatch.setattr(PA, "consider_security_read", lambda security: None)
    monkeypatch.setattr(PA, "consider_security_override", lambda **_k: None)
    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {"p1": object()})
    monkeypatch.setattr(PA, "evaluate_alarm_decision", lambda *a, **k: _DECISION)
    monkeypatch.setattr(PA, "load_kids_home_override", lambda: False)
    monkeypatch.setattr(PA, "load_skip_away_arm_override", lambda: False)
    monkeypatch.setattr(PA, "send_push", lambda *a, **k: None)
    monkeypatch.setattr(PA, "append_trigger_log", lambda event: None)
    # Issue #689: tick() also refreshes the known-people roster every round.
    # Stubbed so these tests can never write the real config/presence_roster.json
    # from their `{"p1": ...}` sentinel household; the roster's own behaviour is
    # covered in tests/unit/presence/test_presence_roster.py.
    monkeypatch.setattr(PA, "remember_known_people", lambda ids: tuple(ids))
    # Issue #875: the blinds-follow-the-alarm hook. Never the real one here —
    # it reads config/blind_alarm.json and would move real blinds.
    monkeypatch.setattr(PA, "follow_alarm", _record_follow_alarm)
    _FOLLOWED.clear()

    monkeypatch.setattr(
        PA, "_sync_arm_block_diagnostic", lambda security_mode, known_person_ids=(): None
    )

    async def fake_sync_missing_block_diagnostic(known_person_ids=()) -> None:
        pass

    monkeypatch.setattr(PA, "_sync_missing_block_diagnostic", fake_sync_missing_block_diagnostic)
    # Same treatment as the arm-block diagnostic above: a cheap local-only step
    # that is not what these tests are about. `_Config` and the `load_people`
    # sentinel are deliberately minimal, so the real helper (#598) can't read
    # them. Its own logic is covered in tests/unit/presence/test_presence_engine.py; that it
    # is wired into tick() at all is asserted separately below.
    monkeypatch.setattr(
        PA,
        "_consume_satisfied_disarm",
        lambda security_mode, known_person_ids=(): None,
    )


def test_presence_tick_applies_arm_via_confirm_helper_and_records_ok(monkeypatch) -> None:
    recorded: list[dict] = []
    applied: list[tuple] = []
    _wire_common(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        assert action == "arm"
        return _FakeConfirmState("armed")

    async def fake_record_alarm_action(**kw) -> None:
        recorded.append(kw)

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "mark_decision_applied", lambda d, o: applied.append((d, o)))
    monkeypatch.setattr(PA, "set_kids_home_override", lambda v: None)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    asyncio.run(PA.tick())

    assert recorded == [
        {
            "source": PA.SOURCE_PRESENCE,
            "action": "arm",
            "outcome": PA.OUTCOME_OK,
            "detail": _DECISION.reason,
        }
    ]
    assert applied == [(_DECISION, "armed")]


def test_presence_tick_alerts_only_after_confirm_helper_exhausts_retries(monkeypatch) -> None:
    """Regression for today's real false alarm: presence-triggered arm/disarm
    previously had zero retry and alerted on the very first raised exception.
    Now the failure only reaches here after ``confirm_alarm_action`` has
    exhausted its own read-only backoff retries."""

    recorded: list[dict] = []
    _wire_common(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        raise RiscoCommandError("RISCO rejected 'arm': D:")

    async def fake_record_alarm_action(**kw) -> None:
        recorded.append(kw)

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    asyncio.run(PA.tick())

    assert recorded == [
        {
            "source": PA.SOURCE_PRESENCE,
            "action": "arm",
            "outcome": PA.OUTCOME_ERROR,
            "error": "RISCO rejected 'arm': D:",
            "detail": _DECISION.reason,
            "dedupe_key": "presence:arm",
        }
    ]


def test_presence_tick_push_never_blocks_the_event_loop(monkeypatch) -> None:
    """Regression for #635: ``send_push`` is blocking network I/O (one
    pywebpush POST per subscription) and this tick shares uvicorn's single
    event loop, so calling it inline stalled the whole webapp on every
    auto-arm/disarm."""

    _wire_common(monkeypatch)
    monkeypatch.setattr(PA, "send_push", lambda *a, **k: time.sleep(BLOCK_S))

    async def fake_confirm(action: str) -> _FakeConfirmState:
        return _FakeConfirmState("armed")

    async def fake_record_alarm_action(**kw) -> None:
        pass

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "mark_decision_applied", lambda d, o: None)
    monkeypatch.setattr(PA, "set_kids_home_override", lambda v: None)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    stall, elapsed = asyncio.run(run_watching_the_loop(PA.tick()))

    assert elapsed >= BLOCK_S, "the blocking push did not actually run"
    assert stall < BLOCK_S / 2, f"event loop stalled {stall:.3f}s inside tick()"


def test_evaluate_current_decision_considers_every_tracked_person(monkeypatch) -> None:
    """Regression for #490: a person hidden from the Presence UI list (a
    display-only declutter toggle in ``config/presence_hidden.json``) must
    still be evaluated by the arm/disarm decision, not silently dropped -
    hiding one of two tracked people previously made the automation blind to
    them while still acting on the other.
    """

    captured: dict = {}

    def fake_evaluate(people, **kwargs):
        captured["people"] = list(people)
        return None

    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {"ana": object(), "roberto": object()})
    monkeypatch.setattr(PA, "evaluate_alarm_decision", fake_evaluate)
    monkeypatch.setattr(PA, "load_kids_home_override", lambda: False)
    monkeypatch.setattr(PA, "load_skip_away_arm_override", lambda: False)

    PA._evaluate_current_decision("disarmed")

    assert len(captured["people"]) == 2


def test_evaluate_current_decision_warns_loudly_when_no_people_tracked(
    monkeypatch, caplog
) -> None:
    """Regression for #490: an empty people list after loading must not be a
    silent no-op - it needs a visible log line so it's diagnosable."""

    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {})

    with caplog.at_level(logging.WARNING, logger=PA.logger.name):
        result = PA._evaluate_current_decision("disarmed")

    assert result is None
    assert any("no tracked people" in record.message for record in caplog.records)


def test_sync_arm_block_diagnostic_logs_once_per_episode(monkeypatch, caplog) -> None:
    """Regression for #531: a real-world case where one tracked person's
    presence stayed stuck 'home' overnight, silently blocking auto-arm with
    no trace anywhere. The diagnostic must persist the block and log it once
    when it appears - and not again on a repeat tick with unchanged state.
    """

    from src.presence.presence_engine import PresenceBlock

    block = PresenceBlock(key="block:ana:t0", blocking_person_ids=("ana",), since=datetime(2026, 7, 25, 20, 21, tzinfo=timezone.utc))
    seen_keys: set[str] = set()

    def fake_set_arm_block(b: PresenceBlock, **kw) -> ArmBlockObservation:
        # Mirrors the real function's contract: `changed` only the first time a
        # given block key is observed.
        is_new = b.key not in seen_keys
        seen_keys.add(b.key)
        return ArmBlockObservation(changed=is_new, notify=False)

    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {"ana": object(), "roberto": object()})
    monkeypatch.setattr(PA, "evaluate_arm_block", lambda people, **kw: block)
    monkeypatch.setattr(PA, "set_arm_block", fake_set_arm_block)

    with caplog.at_level(logging.INFO, logger=PA.logger.name):
        PA._sync_arm_block_diagnostic("disarmed")
        PA._sync_arm_block_diagnostic("disarmed")

    block_logs = [r.message for r in caplog.records if "Auto-arm blocked" in r.message]
    assert len(block_logs) == 1
    assert "ana" in block_logs[0]


def test_sync_arm_block_diagnostic_never_sends_an_alert(monkeypatch) -> None:
    """The still-home block is a Settings note only: even when the store says a
    notification would be due, nothing is sent."""

    from src.presence.presence_engine import PresenceBlock

    block = PresenceBlock(
        key="block:p1:2026-07-25T20:21:21+00:00",
        blocking_person_ids=("p1",),
        since=datetime(2026, 7, 25, 20, 21, 21, tzinfo=timezone.utc),
    )
    recorded: list[dict] = []

    async def fake_record_alarm_action(**kw) -> bool:
        recorded.append(kw)
        return True

    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {"p1": object(), "p2": object()})
    monkeypatch.setattr(PA, "evaluate_arm_block", lambda people, **kw: block)
    monkeypatch.setattr(
        PA, "set_arm_block",
        lambda b, **kw: ArmBlockObservation(changed=True, notify=True),
    )
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    PA._sync_arm_block_diagnostic("disarmed")

    assert recorded == []


def test_sync_missing_block_diagnostic_wires_attempt_and_notified_markers(monkeypatch) -> None:
    """The call site stamps every attempt regardless of outcome, and marks the
    episode notified only once the send is confirmed."""

    from src.presence.presence_engine import MissingPresenceBlock

    block = MissingPresenceBlock(key="missing:p1", missing_person_ids=("p1",))
    attempted: list[str] = []
    notified: list[str] = []
    recorded: list[dict] = []

    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {"p2": object()})
    monkeypatch.setattr(PA, "evaluate_missing_block", lambda people, **kw: block)
    monkeypatch.setattr(
        PA, "set_missing_block",
        lambda b, **kw: ArmBlockObservation(changed=True, notify=True),
    )
    monkeypatch.setattr(PA, "mark_missing_block_attempted", lambda key, **kw: attempted.append(key))
    monkeypatch.setattr(PA, "mark_missing_block_notified", lambda key: notified.append(key))

    async def fake_declined(**kw) -> bool:
        recorded.append(kw)
        return False

    monkeypatch.setattr(PA, "record_alarm_action", fake_declined)
    asyncio.run(PA._sync_missing_block_diagnostic(("p1", "p2")))
    assert attempted == [block.key]
    assert notified == []
    assert recorded[0]["outcome"] == PA.OUTCOME_BLOCKED
    assert "p1 has no presence record" in recorded[0]["error"]
    assert recorded[0]["dedupe_key"].startswith("presence:missing_blocked:missing:p1:")

    async def fake_sent(**kw) -> bool:
        return True

    monkeypatch.setattr(PA, "record_alarm_action", fake_sent)
    asyncio.run(PA._sync_missing_block_diagnostic(("p1", "p2")))
    assert attempted == [block.key, block.key]
    assert notified == [block.key]


def test_presence_tick_consumes_satisfied_disarm(monkeypatch) -> None:
    """tick() must retire an already-satisfied disarm arrival every poll (#598).

    `_wire_common` stubs the helper out for the apply-path tests, so this is the
    one place that proves the call site exists and gets the panel's real mode.
    """
    seen: list[tuple] = []
    _wire_common(monkeypatch)
    monkeypatch.setattr(
        PA,
        "_consume_satisfied_disarm",
        lambda mode, known_person_ids=(): seen.append(
            (mode, known_person_ids)
        ),
    )
    monkeypatch.setattr(PA, "evaluate_alarm_decision", lambda *a, **k: None)

    asyncio.run(PA.tick())

    # ...and the roster it must refuse to act on when incomplete (#689).
    assert seen == [("disarmed", ("p1",))]


def test_presence_tick_wires_missing_block_diagnostic(monkeypatch) -> None:
    """tick() must call the missing-block diagnostic every round, handed the
    roster - `_wire_common` stubs it out for the apply-path tests, so this is
    the one place that proves the call site exists."""
    seen: list = []
    _wire_common(monkeypatch)

    async def fake(known_person_ids=()) -> None:
        seen.append(known_person_ids)

    monkeypatch.setattr(PA, "_sync_missing_block_diagnostic", fake)
    monkeypatch.setattr(PA, "evaluate_alarm_decision", lambda *a, **k: None)

    asyncio.run(PA.tick())

    assert seen == [("p1",)]


def _entity(entity_id: str, name: str, *, last_seen=None, at_home=None):
    from src.presence.presence_client import PresenceEntity

    return PresenceEntity(
        entity_id=entity_id,
        name=name,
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


def _cache(entities):
    from app.webapp.presence_refresher import PresenceDiagnosticsCache

    return PresenceDiagnosticsCache(entities=entities)


def _run_tick_with_find_my(
    monkeypatch, tmp_path, people, entities, guardians: tuple[str, ...] = ()
) -> list[str]:
    """Run tick() against the real engine with the given Shortcut people and
    Find My entities; return the actions sent to the panel."""
    import src.presence.presence_engine as P

    _wire_common(monkeypatch)
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    monkeypatch.setattr(PA, "evaluate_alarm_decision", P.evaluate_alarm_decision)
    monkeypatch.setattr(PA, "load_people", lambda: {p.person_id: p for p in people})
    monkeypatch.setattr(
        PA, "load_automation_config",
        lambda: P.PresenceAutomationConfig(
            auto_arm_enabled=True, auto_disarm_enabled=True, arm_away_after_s=60,
        ),
    )
    monkeypatch.setattr(PA, "get_cache", lambda: _cache(entities))
    monkeypatch.setattr(PA, "load_presence_display_names", lambda: {})
    monkeypatch.setattr(
        PA, "_load_guardian_home_config", lambda: PA.GuardianHomeConfig(names=guardians)
    )
    sent: list[str] = []

    async def fake_confirm(action: str) -> _FakeConfirmState:
        sent.append(action)
        return _FakeConfirmState("armed")

    async def fake_record_alarm_action(**kw) -> None:
        pass

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)
    monkeypatch.setattr(PA, "set_kids_home_override", lambda v: None)
    asyncio.run(PA.tick())
    return sent


def test_a_disagreeing_find_my_read_never_overrides_the_shortcut(monkeypatch, tmp_path) -> None:
    """Both Shortcut people left; a fresher Find My read still says p1 is
    home. The Shortcut decides: the house arms."""
    import src.presence.presence_engine as P

    left = datetime.now(timezone.utc) - timedelta(minutes=10)
    people = [
        P.PersonPresence("p1", "away", left - timedelta(days=4)),
        P.PersonPresence("p2", "away", left),
    ]
    entities = [_entity("dev-1", "P1", last_seen=datetime.now(timezone.utc), at_home=True)]

    assert _run_tick_with_find_my(monkeypatch, tmp_path, people, entities) == ["arm"]


def test_find_my_alone_never_holds_the_arm_for_a_shortcut_person(monkeypatch, tmp_path) -> None:
    """Find My is a guardian's source only: with no guardian configured, a
    Shortcut person's at-home Find My read holds nothing."""
    import src.presence.presence_engine as P

    left = datetime.now(timezone.utc) - timedelta(minutes=10)
    people = [P.PersonPresence("p2", "away", left)]
    entities = [_entity("dev-2", "P2", last_seen=datetime.now(timezone.utc), at_home=True)]

    assert _run_tick_with_find_my(monkeypatch, tmp_path, people, entities) == ["arm"]


def test_a_member_without_a_shortcut_still_holds_the_arm_via_find_my(monkeypatch, tmp_path) -> None:
    """The guardian has no Shortcut, so Find My is their source: everyone with a
    Shortcut left, the guardian is home, the panel gets no arm and the
    "someone is home, not arming" notice goes out."""
    import src.presence.presence_engine as P

    left = datetime.now(timezone.utc) - timedelta(minutes=10)
    people = [P.PersonPresence("p2", "away", left)]
    entities = [_entity("dev-3", "Guardian", last_seen=datetime.now(timezone.utc), at_home=True)]
    notified: list[str] = []

    async def fake_notify(name: str) -> None:
        notified.append(name)

    monkeypatch.setattr(PA, "_notify_guardian_hold", fake_notify)
    sent = _run_tick_with_find_my(
        monkeypatch, tmp_path, people, entities, guardians=("Guardian",)
    )
    assert sent == []
    assert notified == ["Guardian"]


def test_load_guardian_home_config_parses_env(monkeypatch) -> None:
    monkeypatch.setenv("PRESENCE_GUARDIAN_HOME_NAMES", "Nonna, Nonno")
    monkeypatch.setenv("PRESENCE_GUARDIAN_HOME_STALE_AFTER_S", "3600")

    cfg = PA._load_guardian_home_config()

    assert cfg.names == ("Nonna", "Nonno")
    assert cfg.stale_after_s == 3600


def test_load_guardian_home_config_defaults_to_disabled(monkeypatch) -> None:
    monkeypatch.delenv("PRESENCE_GUARDIAN_HOME_NAMES", raising=False)
    monkeypatch.delenv("PRESENCE_GUARDIAN_HOME_STALE_AFTER_S", raising=False)

    cfg = PA._load_guardian_home_config()

    assert cfg.names == ()
    assert cfg.stale_after_s == PA._GUARDIAN_HOME_STALE_AFTER_S_DEFAULT


def test_read_guardian_matches_fresh_at_home_entity(monkeypatch) -> None:
    monkeypatch.setattr(PA, "load_presence_display_names", lambda: {"dev-nonna": "Nonna"})

    at = datetime(2026, 8, 25, 6, 9, tzinfo=timezone.utc)
    seen = at - timedelta(hours=1)
    cache = _cache([_entity("dev-nonna", "Nonna's iPhone", last_seen=seen, at_home=True)])
    cfg = PA.GuardianHomeConfig(names=("Nonna",), stale_after_s=86400)

    assert PA._read_guardian(cache, cfg, at=at) == PA.GuardianRead(home_name="Nonna")


def test_read_guardian_rejects_stale_reads(monkeypatch) -> None:
    monkeypatch.setattr(PA, "load_presence_display_names", lambda: {"dev-nonna": "Nonna"})

    at = datetime(2026, 8, 25, 6, 9, tzinfo=timezone.utc)
    seen = at - timedelta(hours=25)  # older than the 24h default bound
    cache = _cache([_entity("dev-nonna", "Nonna's iPhone", last_seen=seen, at_home=True)])
    cfg = PA.GuardianHomeConfig(names=("Nonna",), stale_after_s=86400)

    assert PA._read_guardian(cache, cfg, at=at) == PA.GuardianRead()


def test_read_guardian_ignores_not_at_home(monkeypatch) -> None:
    monkeypatch.setattr(PA, "load_presence_display_names", lambda: {"dev-nonna": "Nonna"})

    at = datetime(2026, 8, 25, 6, 9, tzinfo=timezone.utc)
    cache = _cache([_entity("dev-nonna", "Nonna's iPhone", last_seen=at, at_home=False)])
    cfg = PA.GuardianHomeConfig(names=("Nonna",), stale_after_s=86400)

    assert PA._read_guardian(cache, cfg, at=at) == PA.GuardianRead()


def test_read_guardian_no_names_configured_is_a_noop(monkeypatch) -> None:
    at = datetime(2026, 8, 25, 6, 9, tzinfo=timezone.utc)
    cache = _cache([_entity("dev-nonna", "Nonna", last_seen=at, at_home=True)])
    cfg = PA.GuardianHomeConfig(names=(), stale_after_s=86400)

    assert PA._read_guardian(cache, cfg, at=at) == PA.GuardianRead()


def test_presence_tick_holds_arm_and_notifies_on_guardian_home(monkeypatch) -> None:
    """Issue #693: tick() must route a guardian_hold decision to a direct
    Telegram notification, never through confirm_alarm_action/RISCO, and mark
    it applied so it doesn't re-notify on the very next poll."""

    _wire_common(monkeypatch)
    hold_decision = PresenceDecision(
        kind="guardian_hold",
        action="hold",
        key="guardian_hold:Nonna:2026-08-25T06:08:42+00:00",
        reason="everyone tracked away, but Nonna is home",
        transition_at=datetime(2026, 8, 25, 6, 8, 42, tzinfo=timezone.utc),
    )
    monkeypatch.setattr(PA, "evaluate_alarm_decision", lambda *a, **k: hold_decision)
    monkeypatch.setattr(PA, "_read_guardian", lambda cache, cfg, at: PA.GuardianRead(home_name="Nonna"))

    applied: list[tuple] = []
    notified: list[str] = []
    monkeypatch.setattr(PA, "mark_decision_applied", lambda d, o: applied.append((d, o)))

    async def fake_notify(name: str) -> None:
        notified.append(name)

    monkeypatch.setattr(PA, "_notify_guardian_hold", fake_notify)

    def boom_confirm(action: str):
        raise AssertionError("guardian_hold must never call confirm_alarm_action")

    monkeypatch.setattr(PA, "confirm_alarm_action", boom_confirm)

    asyncio.run(PA.tick())

    assert applied == [(hold_decision, "held")]
    assert notified == ["Nonna"]


def test_consume_satisfied_disarm_marks_and_is_idempotent(monkeypatch, tmp_path) -> None:
    """The helper itself, against the real engine rather than the stubs."""
    import src.presence.presence_engine as P

    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    arrival = datetime(2026, 8, 1, 17, 51, 39, tzinfo=timezone.utc)
    person = P.PersonPresence(
        person_id="roberto", state="home", updated_at=arrival, state_since=arrival,
    )
    monkeypatch.setattr(PA, "load_people", lambda: {"roberto": person})
    monkeypatch.setattr(
        PA, "load_automation_config",
        lambda: P.PresenceAutomationConfig(auto_disarm_enabled=True, stale_after_s=10**9),
    )

    PA._consume_satisfied_disarm("disarmed")
    assert P._last_key("disarm") == f"disarm:{arrival.isoformat()}"

    # Second pass has nothing left to retire.
    marked: list[str] = []
    monkeypatch.setattr(PA, "mark_disarm_satisfied", lambda key: marked.append(key))
    PA._consume_satisfied_disarm("disarmed")
    assert marked == []


def test_a_successful_action_is_not_reported_as_failed_when_bookkeeping_read_fails(
    monkeypatch,
) -> None:
    """Issue #689: `mark_decision_applied` reads `presence_state.json`. Since an
    unreadable store now raises instead of degrading to empty, a hiccup there
    used to land inside the `confirm_alarm_action` try and fire a Telegram alert
    claiming an arm failed that the panel had actually accepted."""

    from src._schedule_store import StoreUnreadableError

    recorded: list[dict] = []
    _wire_common(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        return _FakeConfirmState("armed")

    def exploding_mark(decision, outcome):
        raise StoreUnreadableError("could not read presence_state.json")

    async def fake_record_alarm_action(**kw) -> None:
        recorded.append(kw)

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "mark_decision_applied", exploding_mark)
    monkeypatch.setattr(PA, "set_kids_home_override", lambda v: None)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    asyncio.run(PA.tick())

    assert [r["outcome"] for r in recorded] == [PA.OUTCOME_OK]
    assert "error" not in recorded[0]


def test_presence_tick_lets_the_blinds_follow_a_confirmed_action(monkeypatch) -> None:
    """#875: the blinds hook runs once, after the panel confirmed the arm."""
    _wire_common(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        return _FakeConfirmState("armed")

    async def fake_record_alarm_action(**kw) -> None:
        pass

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "mark_decision_applied", lambda d, o: None)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    asyncio.run(PA.tick())

    assert _FOLLOWED == [("arm", "arm")]


def test_presence_tick_never_moves_blinds_when_the_action_failed(monkeypatch) -> None:
    _wire_common(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        raise RiscoCommandError("RISCO rejected 'arm': D:")

    async def fake_record_alarm_action(**kw) -> None:
        pass

    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)

    asyncio.run(PA.tick())

    assert _FOLLOWED == []


def _count_security_logins(monkeypatch) -> list:
    """Wire a presence tick with no decision and count its RISCO reads on a fake clock."""
    import app.webapp.read_snapshot as RS
    import app.webapp.routers.security.security  # noqa: F401 — registers the "security" snapshot

    _wire_common(monkeypatch)
    monkeypatch.setattr(PA, "_evaluate_current_decision", lambda *a, **k: None)
    logins: list = []

    async def fake_fetch_security_state() -> _FakeSecurity:
        logins.append(RS.time.monotonic())
        return _FakeSecurity("disarmed")

    monkeypatch.setattr(PA, "fetch_security_state", fake_fetch_security_state)
    monkeypatch.setattr(
        "app.webapp.routers.security.security.fetch_security_state", fake_fetch_security_state
    )
    now = [1000.0]
    monkeypatch.setattr(RS.time, "monotonic", lambda: now[0])
    return [logins, now]


def test_presence_tick_with_no_tab_logs_in_only_at_the_snapshot_cadence(monkeypatch) -> None:
    from app.webapp.routers.security.security import SECURITY_SNAPSHOT

    logins, now = _count_security_logins(monkeypatch)

    async def ten_minutes() -> None:
        for _ in range(60):  # the presence loop's 10 s poll
            await PA.tick()
            now[0] += 10

    asyncio.run(ten_minutes())
    # One login per max_age_s window (20 s): at exact 10 s steps a read at
    # age 20 still serves from memory, so every third tick logs in. Reading
    # RISCO itself every tick would be 60.
    assert len(logins) == 20
    assert all(b - a > SECURITY_SNAPSHOT.max_age_s for a, b in zip(logins, logins[1:]))


def test_presence_tick_with_a_tab_open_adds_no_login_of_its_own(monkeypatch) -> None:
    from app.webapp.routers.security.security import SECURITY_SNAPSHOT

    logins, now = _count_security_logins(monkeypatch)

    async def ten_minutes() -> None:
        for _ in range(60):
            await SECURITY_SNAPSHOT.read()  # the tab's poll keeps the demand window open
            await SECURITY_SNAPSHOT.tick_once()  # the endpoint's own 10 s refresh
            now[0] += 5
            await PA.tick()  # half a period later, served from that refresh
            now[0] += 5

    asyncio.run(ten_minutes())
    # Only the endpoint's cadence: one login per 10 s. Presence reading RISCO
    # itself alongside would double it to 120.
    assert len(logins) == 60


def test_presence_coordinated_recheck_forces_a_fresh_read(monkeypatch) -> None:
    from app.webapp.routers.security.security import SECURITY_SNAPSHOT

    logins, _now = _count_security_logins(monkeypatch)

    async def fake_confirm(action: str) -> _FakeConfirmState:
        return _FakeConfirmState("armed")

    async def fake_record_alarm_action(**kw) -> None:
        pass

    calls = iter([_DECISION, _DECISION])
    monkeypatch.setattr(PA, "_evaluate_current_decision", lambda *a, **k: next(calls))
    monkeypatch.setattr(PA, "confirm_alarm_action", fake_confirm)
    monkeypatch.setattr(PA, "record_alarm_action", fake_record_alarm_action)
    monkeypatch.setattr(PA, "mark_decision_applied", lambda decision, outcome: None)

    asyncio.run(PA.tick())
    # The first read fetched, and the re-check before actuating fetched again
    # rather than trusting the snapshot it had just filled.
    assert len(logins) == 2
    assert SECURITY_SNAPSHOT.describe()["age_seconds"] == 0.0

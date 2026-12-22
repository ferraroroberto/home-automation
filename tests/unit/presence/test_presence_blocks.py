"""Presence engine arm and missing blocks: notification dwell, the
webhook-only presence rule and state-file write churn."""

from datetime import datetime, timedelta, timezone

from src.presence import presence_blocks as B
from src.presence import presence_engine as P
from tests.unit.presence.test_presence_engine import _person

# --- missing-block notification dwell ---
#
# The dwell, retry cooldown and confirmed-delivery latch serve only the
# missing-record alert; the arm block never notifies.


_ANA_IN = datetime(2026, 8, 1, 17, 51, 7, 924162, tzinfo=timezone.utc)
_ROB_IN = datetime(2026, 8, 1, 17, 51, 39, 885749, tzinfo=timezone.utc)
_ALERTED_AT = datetime(2026, 8, 1, 17, 51, 27, 903472, tzinfo=timezone.utc)


def _ana_block() -> P.MissingPresenceBlock:
    return P.MissingPresenceBlock(key="missing:ana", missing_person_ids=("ana",))


def test_record_back_inside_the_dwell_does_not_notify(monkeypatch, tmp_path):
    """A record that reappears inside the dwell never pages."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()

    first = B.set_missing_block(block, dwell_s=900, at=_ANA_IN + timedelta(seconds=10))
    assert first.changed is True      # still worth logging + showing in the UI
    assert first.notify is False      # ...but not worth paging about

    assert B.set_missing_block(block, dwell_s=900, at=_ALERTED_AT).notify is False

    # The record comes back; the block evaporates on its own.
    cleared = B.set_missing_block(None, dwell_s=900, at=_ROB_IN)
    assert cleared.changed is True and cleared.notify is False


def test_missing_block_notifies_once_after_dwell(monkeypatch, tmp_path):
    """A record that stays missing pages - once - after the dwell."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()

    assert B.set_missing_block(block, dwell_s=900, at=_ANA_IN).notify is False
    assert B.set_missing_block(
        block, dwell_s=900, at=_ANA_IN + timedelta(seconds=899)
    ).notify is False
    assert B.set_missing_block(
        block, dwell_s=900, at=_ANA_IN + timedelta(seconds=900)
    ).notify is True
    # A confirmed send (#601) is what latches "already notified" - without it
    # the episode would keep reporting `notify=True` forever.
    B.mark_missing_block_notified(block.key)
    # And not again on later ticks of the same episode.
    for extra in (901, 1200, 7200):
        assert B.set_missing_block(
            block, dwell_s=900, at=_ANA_IN + timedelta(seconds=extra)
        ).notify is False


# --- a send that's due but not (yet) confirmed sent (issue #601) ---
#
# Marking an episode notified the moment a send became due would let a
# failed/unconfigured notifier silently burn its one-and-only alert, since
# `block.key` stays stable for as long as the record stays missing.


def test_notify_due_is_not_marked_notified_until_confirmed(monkeypatch, tmp_path):
    """A send that never happens (declined, failed, no notifier) must not burn
    the episode's alert - `set_missing_block` alone must never latch `notified`."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()
    B.set_missing_block(block, dwell_s=900, at=_ANA_IN)  # establishes first_seen

    at = _ANA_IN + timedelta(seconds=900)
    assert B.set_missing_block(block, dwell_s=900, at=at).notify is True
    # Nothing marked it delivered - still due on a later tick, once the retry
    # cooldown (untouched here) has elapsed.
    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=B._ARM_BLOCK_RETRY_COOLDOWN_S)
    ).notify is True


def test_failed_attempt_backs_off_instead_of_retrying_every_tick(monkeypatch, tmp_path):
    """A declined/failed send must retry on a *later* tick, not every ~10s
    poll tick - `mark_missing_block_attempted` is what backs this off."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()
    B.set_missing_block(block, dwell_s=900, at=_ANA_IN)  # establishes first_seen

    at = _ANA_IN + timedelta(seconds=900)
    assert B.set_missing_block(block, dwell_s=900, at=at).notify is True
    B.mark_missing_block_attempted(block.key, at=at)  # attempted, but not confirmed sent

    # A tick shortly after (the ~10s presence poll cadence) must not retry yet.
    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=10)
    ).notify is False
    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=B._ARM_BLOCK_RETRY_COOLDOWN_S - 1)
    ).notify is False
    # Once the cooldown window elapses, a retry is due again.
    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=B._ARM_BLOCK_RETRY_COOLDOWN_S)
    ).notify is True


def test_mark_missing_block_notified_ignores_a_stale_key(monkeypatch, tmp_path):
    """A confirmed send for an episode that has since moved on must not mark
    the wrong (current) episode as notified."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()
    B.set_missing_block(block, dwell_s=900, at=_ANA_IN)  # establishes first_seen
    at = _ANA_IN + timedelta(seconds=900)
    B.set_missing_block(block, dwell_s=900, at=at)

    B.mark_missing_block_notified("some-other-episode-key")

    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=B._ARM_BLOCK_RETRY_COOLDOWN_S)
    ).notify is True


def test_mark_missing_block_attempted_ignores_a_stale_key(monkeypatch, tmp_path):
    """An attempt timestamp for a superseded episode must not throttle the
    current one."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()
    B.set_missing_block(block, dwell_s=900, at=_ANA_IN)  # establishes first_seen
    at = _ANA_IN + timedelta(seconds=900)
    B.set_missing_block(block, dwell_s=900, at=at)

    B.mark_missing_block_attempted("some-other-episode-key", at=at)

    # The (misdirected) attempt must not have started this episode's cooldown.
    assert B.set_missing_block(
        block, dwell_s=900, at=at + timedelta(seconds=1)
    ).notify is True


def test_new_episode_restarts_the_dwell(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    first = _ana_block()
    B.set_missing_block(first, dwell_s=900, at=_ANA_IN)
    assert B.set_missing_block(
        first, dwell_s=900, at=_ANA_IN + timedelta(seconds=900)
    ).notify is True

    # A different set of blocking people is a different episode.
    second = P.MissingPresenceBlock(
        key="missing:ana,roberto", missing_person_ids=("ana", "roberto"),
    )
    at = _ANA_IN + timedelta(seconds=1000)
    assert B.set_missing_block(second, dwell_s=900, at=at).notify is False
    assert B.set_missing_block(
        second, dwell_s=900, at=at + timedelta(seconds=900)
    ).notify is True


def test_recurring_block_after_clear_notifies_again(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = _ana_block()
    B.set_missing_block(block, dwell_s=900, at=_ANA_IN)
    assert B.set_missing_block(
        block, dwell_s=900, at=_ANA_IN + timedelta(seconds=900)
    ).notify is True
    B.set_missing_block(None, dwell_s=900, at=_ANA_IN + timedelta(hours=1))

    back = _ANA_IN + timedelta(hours=2)
    assert B.set_missing_block(block, dwell_s=900, at=back).notify is False
    assert B.set_missing_block(
        block, dwell_s=900, at=back + timedelta(seconds=900)
    ).notify is True


def test_arm_block_is_visible_in_the_api_at_once(monkeypatch, tmp_path):
    """The still-home block is a Settings note: shown at once, never paged."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = P.PresenceBlock(
        key=f"block:ana:{_ANA_IN.isoformat()}", blocking_person_ids=("ana",), since=_ANA_IN,
    )
    B.set_arm_block(block, at=_ANA_IN + timedelta(seconds=10))
    assert B.load_arm_block() == {
        "blocked": True,
        "person_ids": ["ana"],
        "since": _ANA_IN.isoformat(),
    }


def test_arm_block_dwell_config_round_trips(tmp_path):
    path = tmp_path / "presence_automation.json"
    path.write_text('{"arm_block_notify_after_s": 120}', encoding="utf-8")
    assert P.load_automation_config(path).arm_block_notify_after_s == 120
    # Absent / malformed -> the default dwell, never an instant page.
    for body in ('{}', '{"arm_block_notify_after_s": null}', '{"arm_block_notify_after_s": "x"}'):
        path.write_text(body, encoding="utf-8")
        assert P.load_automation_config(path).arm_block_notify_after_s == 900


# --- the Shortcut is the only presence source for a webhook person ---
#
# A Shortcut is edge-triggered (Arrive/Leave, no heartbeat), so an old report
# is someone who stayed put, not a broken feed. Its age never blocks a decision.


def test_old_shortcut_report_still_arms(monkeypatch, tmp_path):
    """p1's last Shortcut report is four days old; the house still arms."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    t0 = datetime(2026, 8, 11, 6, 0, tzinfo=timezone.utc)
    cfg = P.PresenceAutomationConfig(
        auto_arm_enabled=True, arm_away_after_s=60, stale_after_s=3600,
    )
    decision = P.evaluate_alarm_decision(
        [_person("p2", "away", t0), _person("p1", "away", t0 - timedelta(days=4))],
        security_mode="disarmed",
        config=cfg,
        at=t0 + timedelta(minutes=5),
    )
    assert decision is not None and decision.kind == "arm"


def test_old_shortcut_home_report_still_blocks_the_arm(monkeypatch, tmp_path):
    """An old "home" report is still home: the arm waits, and the Settings note
    names who."""
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    t0 = datetime(2026, 8, 11, 6, 0, tzinfo=timezone.utc)
    cfg = P.PresenceAutomationConfig(
        auto_arm_enabled=True, arm_away_after_s=60, stale_after_s=3600,
    )
    people = [_person("p2", "away", t0), _person("p1", "home", t0 - timedelta(days=4))]
    at = t0 + timedelta(minutes=5)
    assert P.evaluate_alarm_decision(
        people, security_mode="disarmed", config=cfg, at=at
    ) is None
    block = P.evaluate_arm_block(people, security_mode="disarmed", config=cfg)
    assert block is not None and block.blocking_person_ids == ("p1",)


def test_retired_corroboration_window_key_is_ignored(tmp_path):
    """A live config still carrying the retired key loads without error."""
    path = tmp_path / "presence_automation.json"
    path.write_text('{"icloud_corroboration_window_s": 3600}', encoding="utf-8")
    cfg = P.load_automation_config(path)
    assert not hasattr(cfg, "icloud_corroboration_window_s")


def test_evaluate_missing_block_names_only_missing_people(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    t0 = datetime(2026, 6, 23, 10, 0, tzinfo=timezone.utc)
    cfg = P.PresenceAutomationConfig(auto_arm_enabled=True, stale_after_s=60)
    # p2's report is far past stale_after_s: no longer anyone's concern.
    block = P.evaluate_missing_block(
        [_person("p2", "away", t0 - timedelta(days=3))],
        config=cfg,
        known_person_ids=("p1", "p2"),
    )
    assert block is not None
    assert block.missing_person_ids == ("p1",)
    assert block.key == "missing:p1"


def test_evaluate_missing_block_is_quiet_when_everyone_has_a_record(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    t0 = datetime(2026, 6, 23, 10, 0, tzinfo=timezone.utc)
    cfg = P.PresenceAutomationConfig(auto_arm_enabled=True, stale_after_s=3600)
    assert P.evaluate_missing_block(
        [_person("p1", "away", t0 - timedelta(days=9)), _person("p2", "away", t0)],
        config=cfg,
        known_person_ids=("p1", "p2"),
    ) is None


def test_set_missing_block_keeps_its_own_namespace(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "STATE_PATH", tmp_path / "presence_state.json")
    block = P.MissingPresenceBlock(key="missing:p1", missing_person_ids=("p1",))
    B.set_missing_block(block, dwell_s=0)
    assert B._MISSING_BLOCK.load() == {"blocked": True, "person_ids": ["p1"]}
    # Independent state namespace: the arm-block diagnostic must be unaffected.
    assert B.load_arm_block() == {"blocked": False, "person_ids": [], "since": None}

    cleared = B.set_missing_block(None)
    assert cleared.changed is True and cleared.notify is False
    assert B._MISSING_BLOCK.load() == {"blocked": False, "person_ids": []}


# --- write churn on the shared state file (issue #689) ---
#
# Both block diagnostics ran every ~10s tick and saved unconditionally, so
# `presence_state.json` was rewritten four times a tick to persist bytes
# identical to the ones just read. That churn is what kept the file permanently
# mid-`os.replace` and made a concurrent reader's sharing violation - the read
# that came back empty and wiped the roster - near-certain.


def test_unchanged_block_tick_does_not_rewrite_the_state_file(monkeypatch, tmp_path):
    state = tmp_path / "presence_state.json"
    monkeypatch.setattr(P, "STATE_PATH", state)
    since = datetime(2026, 8, 25, 3, 40, tzinfo=timezone.utc)
    block = P.PresenceBlock(
        key="block:roberto:" + since.isoformat(),
        blocking_person_ids=("roberto",),
        since=since,
    )

    B.set_arm_block(block, at=since)
    settled = state.read_bytes()
    mtime = state.stat().st_mtime_ns

    # Same episode, same tick shape, nothing new to record.
    B.set_arm_block(block, at=since + timedelta(seconds=10))
    B.set_arm_block(block, at=since + timedelta(seconds=20))

    assert state.read_bytes() == settled
    assert state.stat().st_mtime_ns == mtime


def test_an_already_clear_block_does_not_rewrite_the_state_file(monkeypatch, tmp_path):
    state = tmp_path / "presence_state.json"
    monkeypatch.setattr(P, "STATE_PATH", state)
    B.set_arm_block(None)
    settled = state.read_bytes()
    mtime = state.stat().st_mtime_ns

    B.set_arm_block(None)
    B.set_arm_block(None)

    assert state.read_bytes() == settled
    assert state.stat().st_mtime_ns == mtime


def test_a_real_block_change_still_persists(monkeypatch, tmp_path):
    """The skip must not swallow an episode that genuinely moved."""

    state = tmp_path / "presence_state.json"
    monkeypatch.setattr(P, "STATE_PATH", state)
    since = datetime(2026, 8, 25, 3, 40, tzinfo=timezone.utc)
    first = P.PresenceBlock(key="block:ana", blocking_person_ids=("ana",), since=since)
    second = P.PresenceBlock(
        key="block:roberto", blocking_person_ids=("roberto",), since=since
    )

    B.set_arm_block(first, at=since)
    assert B.load_arm_block()["person_ids"] == ["ana"]
    assert B.set_arm_block(second, at=since).changed is True
    assert B.load_arm_block()["person_ids"] == ["roberto"]

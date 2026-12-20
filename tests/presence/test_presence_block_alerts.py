"""End-to-end tests for the persisted presence block alerts.

A roster member with no presence record past ``arm_block_notify_after_s``
must reach the owner's phone exactly once per episode, while a block that
clears inside the dwell, a plain unkeyed ``blocked`` row and the still-home
block stay silent. These drive the real episode store
(:mod:`src.presence.presence_blocks`) and the real
:func:`app.webapp.alarm_notify.record_alarm_action`; only the notifier, the
prefs and the clock are faked, so nothing reaches Telegram or the panel.
"""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import pytest

import app.webapp.alarm_notify as AN
import app.webapp.presence_automation as PA
import src.presence.presence_blocks as PB
from src import activity_log
from src.presence.presence_engine import MissingPresenceBlock, PresenceBlock
from src.security.alarm_notify_prefs import AlarmNotifyPrefs

_T0 = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
_DWELL_S = 900


class _Config:
    auto_arm_enabled = True
    auto_disarm_enabled = True
    arm_block_notify_after_s = _DWELL_S


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: List[str] = []

    def send_text(self, text: str) -> None:
        self.sent.append(text)


class _Clock:
    def __init__(self) -> None:
        self.now = _T0

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def wired(monkeypatch, tmp_path: Path):
    """Real block store + real record_alarm_action, fake notifier and clock."""

    clock = _Clock()
    notifier = _FakeNotifier()
    monkeypatch.setattr("src.presence.presence_engine.STATE_PATH", tmp_path / "presence_state.json")
    monkeypatch.setattr(PB, "now_utc", lambda: clock.now)
    monkeypatch.setattr(activity_log, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(AN, "_DEDUPE_PATH", tmp_path / "alarm_notify_dedupe.json")
    AN._last_error_notify.clear()
    monkeypatch.setattr(PA, "load_automation_config", lambda: _Config())
    monkeypatch.setattr(PA, "load_people", lambda: {})
    monkeypatch.setattr(
        PA,
        "record_alarm_action",
        functools.partial(
            AN.record_alarm_action,
            prefs_loader=lambda: AlarmNotifyPrefs(error=True),
            notifier_factory=lambda: notifier,
        ),
    )
    return clock, notifier, tmp_path


def _dedupe(tmp_path: Path) -> dict:
    path = tmp_path / "alarm_notify_dedupe.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


_MISSING = MissingPresenceBlock(key="missing:ana", missing_person_ids=("ana",))


def _tick_missing(monkeypatch, block) -> None:
    monkeypatch.setattr(PA, "evaluate_missing_block", lambda people, **kw: block)
    asyncio.run(PA._sync_missing_block_diagnostic())


def _tick_still_home(monkeypatch, block) -> None:
    monkeypatch.setattr(PA, "evaluate_arm_block", lambda people, **kw: block)
    PA._sync_arm_block_diagnostic("disarmed")


def test_missing_block_past_the_dwell_notifies_once_per_episode(monkeypatch, wired) -> None:
    clock, notifier, tmp_path = wired

    _tick_missing(monkeypatch, _MISSING)
    clock.advance(_DWELL_S - 60)
    _tick_missing(monkeypatch, _MISSING)
    assert notifier.sent == []

    clock.advance(120)
    _tick_missing(monkeypatch, _MISSING)
    for _ in range(6):
        clock.advance(600)
        _tick_missing(monkeypatch, _MISSING)

    assert len(notifier.sent) == 1
    message = notifier.sent[0]
    assert "not armed Full" in message
    assert "ana" in message
    assert "no presence record" in message
    assert any(k.startswith("presence:missing_blocked:") for k in _dedupe(tmp_path))


def test_a_second_same_day_missing_episode_notifies_again(monkeypatch, wired) -> None:
    clock, notifier, _ = wired

    _tick_missing(monkeypatch, _MISSING)
    clock.advance(_DWELL_S + 10)
    _tick_missing(monkeypatch, _MISSING)
    clock.advance(60)
    _tick_missing(monkeypatch, None)
    clock.advance(60)
    _tick_missing(monkeypatch, _MISSING)
    clock.advance(_DWELL_S + 10)
    _tick_missing(monkeypatch, _MISSING)

    assert len(notifier.sent) == 2


def test_still_home_block_never_notifies(monkeypatch, wired) -> None:
    """Someone still home while another person left is the normal state of a
    partly-occupied house: the Settings note shows it, nothing pages."""
    clock, notifier, tmp_path = wired
    block = PresenceBlock(
        key="block:ana:2026-12-19T08:30:00+00:00",
        blocking_person_ids=("ana",),
        since=datetime(2026, 12, 19, 8, 30, tzinfo=timezone.utc),
    )

    _tick_still_home(monkeypatch, block)
    clock.advance(_DWELL_S + 10)
    _tick_still_home(monkeypatch, block)
    clock.advance(600)
    _tick_still_home(monkeypatch, block)

    assert notifier.sent == []
    assert _dedupe(tmp_path) == {}
    assert PB.load_arm_block()["person_ids"] == ["ana"]


def test_block_that_clears_inside_the_dwell_sends_nothing(monkeypatch, wired) -> None:
    clock, notifier, tmp_path = wired

    _tick_missing(monkeypatch, _MISSING)
    clock.advance(_DWELL_S // 2)
    _tick_missing(monkeypatch, None)
    clock.advance(_DWELL_S)
    _tick_missing(monkeypatch, None)

    assert notifier.sent == []
    assert _dedupe(tmp_path) == {}


def test_unkeyed_blocked_row_never_notifies(wired) -> None:
    _, notifier, tmp_path = wired

    sent = asyncio.run(AN.record_alarm_action(
        source=AN.SOURCE_PRESENCE, action="arm", outcome=AN.OUTCOME_BLOCKED,
        error="ana still reported home",
        prefs_loader=lambda: AlarmNotifyPrefs(error=True),
        notifier_factory=lambda: notifier,
    ))

    assert sent is False
    assert notifier.sent == []
    rows = (tmp_path / "alarm.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(rows[0])["outcome"] == "blocked"

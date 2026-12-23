"""A one-off saved after its time never fires, for every schedule feature.

Each case saves through the feature's own setter on a fake clock, then polls
through the shared engine tick with the feature's own latch policy. The fire
callable only records, so nothing is actuated.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Callable, Dict, List

import pytest

from app.webapp import (
    automation,
    blind_schedules,
    security_automation,
    wake_alarm_automation,
)
from src import wake_alarms
from src._schedule_store import DailyFireLatch, FireLatchPolicy, run_due_entries
from src.devices.hvac import hvac_automation
from src.devices.tuya import blind_automation
from src.local_time import HOME_TZ
from src.security import security_schedules


def _at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 6, 22, hour, minute, second, tzinfo=HOME_TZ)


def _once(**changes: object) -> Dict[str, object]:
    return {"id": "once", "time": "08:00", "date": "2026-06-22", **changes}


class _Feature:
    """One feature's save, load and latch policy over a temp store."""

    def __init__(self, policy: FireLatchPolicy, save: Callable, load: Callable) -> None:
        self.policy = policy
        self.save = save
        self.load = load

    def polled(self, *instants: datetime) -> List[str]:
        """The ids the engine tick fires over ``instants``."""
        fired: List[str] = []

        async def fire(entry) -> None:
            fired.append(entry.id)

        latch = DailyFireLatch(self.policy)
        for now in instants:
            asyncio.run(run_due_entries(
                self.load(), now, latch, 120, fire=fire, spend=lambda _entry: None
            ))
        return fired


def _list_feature(module, save: str, load: str, policy: FireLatchPolicy, path: Path) -> _Feature:
    return _Feature(
        policy,
        lambda *raw: getattr(module, save)(list(raw), path),
        partial(getattr(module, load), path),
    )


def _ac_feature(path: Path) -> _Feature:
    def save(*raw: Dict[str, object]) -> None:
        entries = [hvac_automation.clean_schedule_entry(item, "x") for item in raw]
        hvac_automation.set_schedules("unit", entries, path)

    return _Feature(
        automation.FIRE_LATCH_POLICY,
        save,
        lambda: hvac_automation.load_schedules(path).get("unit", []),
    )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[datetime], None]:
    """Set the clock a save is judged against."""
    monkeypatch.setattr("src.activity_log.LOGS_DIR", tmp_path)

    def set_to(now: datetime) -> None:
        monkeypatch.setattr("src._schedule_store.home_now", lambda: now, raising=False)

    return set_to


@pytest.fixture(params=["blinds", "alarm", "wake", "ac"])
def feature(request: pytest.FixtureRequest, tmp_path: Path) -> _Feature:
    path = tmp_path / "store.json"
    if request.param == "ac":
        return _ac_feature(path)
    module, save, load, engine = {
        "blinds": (blind_automation, "set_blind_schedules", "load_blind_schedules",
                   blind_schedules),
        "alarm": (security_schedules, "set_security_schedules", "load_security_schedules",
                  security_automation),
        "wake": (wake_alarms, "set_wake_alarms", "load_wake_alarms", wake_alarm_automation),
    }[request.param]
    return _list_feature(module, save, load, engine.FIRE_LATCH_POLICY, path)


@pytest.mark.parametrize(
    "saved_at, entry",
    [
        # Seconds after its time: inside every engine's grace window.
        (_at(8, 0, 30), _once()),
        # Hours after: still inside the alarm's rest-of-day window.
        (_at(14), _once()),
        (_at(14), _once(date="2026-06-21")),
    ],
)
def test_one_off_saved_after_its_time_never_fires(
    feature: _Feature, clock, saved_at: datetime, entry: Dict[str, object]
) -> None:
    clock(saved_at)
    feature.save(entry)
    assert [e.enabled for e in feature.load()] == [False]
    assert feature.polled(saved_at, _at(23, 30)) == []


def test_one_off_saved_before_its_time_fires_once(feature: _Feature, clock) -> None:
    clock(_at(7, 59))
    feature.save(_once())
    assert feature.polled(_at(7, 59, 30), _at(8, 0, 10), _at(8, 1)) == ["once"]


def test_missed_run_stays_armed_when_the_list_is_saved_again(feature: _Feature, clock) -> None:
    """The app was down at 08:00: saving another entry must not drop the run."""
    clock(_at(7))
    feature.save(_once())
    clock(_at(8, 1))
    feature.save(_once(), {"id": "daily", "time": "08:00"})
    assert sorted(feature.polled(_at(8, 1, 30))) == ["daily", "once"]


@pytest.mark.parametrize(
    "before, after",
    [
        (_once(time="23:00"), _once(time="08:00")),  # moved into the past
        (_once(date="2026-06-23"), _once()),  # moved to today
        (_once(enabled=False), _once()),  # switched on late
    ],
)
def test_one_off_armed_late_by_an_edit_never_fires(
    feature: _Feature, clock, before: Dict[str, object], after: Dict[str, object]
) -> None:
    clock(_at(7))
    feature.save(before)
    clock(_at(14))
    feature.save(after)
    assert [e.enabled for e in feature.load()] == [False]
    assert feature.polled(_at(14), _at(23, 30)) == []

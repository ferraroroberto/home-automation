"""AC schedule weekdays: which days an entry fires on, and its next-run time.

The engine tick runs against a fake clock, a temp schedule store and a
recording fake for the MELCloud write, so nothing reaches a real unit.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

import app.webapp.automation as hvac
from app.webapp.routers.units import _next_schedule_time
from src._schedule_store import DAYS
from src.devices import hvac_automation
from src.devices.hvac_automation import ScheduleEntry, load_schedules
from src.devices.hvac_verify import VerifyConfig
from src.devices.melcloud_client import DeviceInfo

UID = "u1"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
SATURDAY_0800 = datetime(2026, 6, 20, 8, 0, 10)
MONDAY_0800 = datetime(2026, 6, 22, 8, 0, 10)


class _Clock(datetime):
    current = MONDAY_0800

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        return cls.current


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "hvac_schedules.json"
    monkeypatch.setattr(hvac_automation, "SCHEDULES_PATH", path)
    return path


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    recorded: List[Dict[str, Any]] = []

    async def fake_fetch() -> List[DeviceInfo]:
        return [DeviceInfo(
            unit_id=UID, name="Lounge", building="Home", power=False, operation_mode="Heat",
            room_temperature=18.5, set_temperature=23.0, fan_speed="Two",
        )]

    async def fake_set_device_state(unit_id: str, **kw: Any) -> None:
        recorded.append(kw)

    async def no_boost(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(hvac, "datetime", _Clock)
    monkeypatch.setattr(hvac, "load_rules", lambda: {})
    monkeypatch.setattr(hvac, "fetch_devices", fake_fetch)
    monkeypatch.setattr(hvac, "set_device_state", fake_set_device_state)
    monkeypatch.setattr(hvac, "_coordinate_boost", no_boost)
    monkeypatch.setattr(hvac.read_snapshot, "invalidate", lambda _k: None)
    return recorded


def _tick_at(now: datetime) -> None:
    _Clock.current = now
    config = hvac.AutomationConfig(verify=VerifyConfig(enabled=False))
    asyncio.run(hvac._tick(config, hvac._EngineState()))


def _save(path: Path, entry: Dict[str, Any]) -> None:
    path.write_text(json.dumps({UID: [entry]}), encoding="utf-8")


def test_the_fake_dates_are_the_days_they_claim() -> None:
    assert (SATURDAY_0800.weekday(), MONDAY_0800.weekday()) == (5, 0)


def test_a_weekday_entry_does_not_fire_on_saturday_and_fires_on_monday(
    store: Path, writes: List[Dict[str, Any]]
) -> None:
    _save(store, {"id": "s1", "time": "08:00", "power": False, "days": WEEKDAYS})

    _tick_at(SATURDAY_0800)
    assert writes == []

    _tick_at(MONDAY_0800)
    assert [w["power"] for w in writes] == [False]


@pytest.mark.parametrize("stored", [{}, {"days": []}], ids=["missing", "empty"])
def test_an_entry_without_days_still_fires_every_day(
    store: Path, writes: List[Dict[str, Any]], stored: Dict[str, Any]
) -> None:
    _save(store, {"id": "s1", "time": "08:00", "power": False, **stored})

    assert load_schedules()[UID][0].days == list(DAYS)
    _tick_at(SATURDAY_0800)
    _tick_at(MONDAY_0800)
    assert len(writes) == 2


@pytest.mark.parametrize(
    ("now", "entries", "expected"),
    [
        # Saturday: the 07:00 weekday entry waits for Monday, behind Sunday's 21:00.
        (SATURDAY_0800, [("07:00", WEEKDAYS), ("21:00", ["sun"])], "21:00"),
        # Friday evening: the weekend's only entry comes before Monday's.
        (datetime(2026, 6, 19, 22, 0), [("07:00", WEEKDAYS), ("10:00", ["sat"])], "10:00"),
        # Its only day is today and the time has passed: a week from now.
        (datetime(2026, 6, 22, 9, 0), [("08:00", ["mon"])], "08:00"),
        # Later today beats an earlier time tomorrow.
        (MONDAY_0800, [("06:00", ["tue"]), ("23:00", ["mon"])], "23:00"),
    ],
)
def test_next_run_skips_excluded_days(
    now: datetime, entries: List[Any], expected: str
) -> None:
    items = [ScheduleEntry(id=str(i), time=t, days=days) for i, (t, days) in enumerate(entries)]
    assert _next_schedule_time(items, now) == expected


def test_next_run_ignores_disabled_entries() -> None:
    assert _next_schedule_time([ScheduleEntry(enabled=False)], MONDAY_0800) is None

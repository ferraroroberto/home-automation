"""Manual overrides through the engine's real tick: held, detected, resumed, expired.

One synthetic unit whose cloud state is a plain object the writes land on. The
clock is the test's own; nothing reaches MELCloud or a config file.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import app.webapp.automation as engine
import app.webapp.manual_override as manual
from src._schedule_store import StoreUnreadableError
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.devices.hvac.hvac_override import OverrideTracker
from src.devices.hvac.hvac_verify import Request, VerifyConfig
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

UID = "unit-a"
START = datetime(2026, 6, 22, 12, 0, tzinfo=HOME_TZ)
CONFIG = engine.AutomationConfig(verify=VerifyConfig(enabled=False))


def _entry(at: str, **kw: Any) -> ScheduleEntry:
    return ScheduleEntry(**{"id": at, "time": at, "operation_mode": "Heat", "set_temperature": 21.0, **kw})


class House:
    """One running unit in a cold room, so the rule raises its setpoint at every chance."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = START
        self.writes: List[Dict[str, Any]] = []
        self.events: List[tuple] = []
        self.obeys = True
        self.unit = DeviceInfo(
            unit_id=UID, name="Unit A", building="Test", power=True, operation_mode="Heat",
            room_temperature=18.0, set_temperature=20.0, fan_speed="Auto", actual_fan_speed="One",
            operation_modes=["Heat", "Cool"], temp_ranges={"Heat": (10.0, 31.0), "Cool": (16.0, 31.0)},
        )
        self.rules = {UID: TempRule(enabled=True, heat_target=22.0, cool_target=24.0)}
        self.schedules: Dict[str, List[ScheduleEntry]] = {UID: [_entry("14:00")]}
        house = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ANN001
                return house.now

        async def fetch() -> List[DeviceInfo]:
            return [house.unit]

        clock = SimpleNamespace(
            time=lambda: house.now.timestamp(), monotonic=lambda: house.now.timestamp()
        )
        for module in (engine, manual):
            monkeypatch.setattr(module, "datetime", _Clock)
            monkeypatch.setattr(module, "time", clock)
            monkeypatch.setattr(module, "load_rules", lambda: house.rules)
            monkeypatch.setattr(module, "load_schedules", lambda: house.schedules)
        monkeypatch.setattr(engine, "fetch_units", fetch)
        monkeypatch.setattr(engine, "_write_unit", self.write)
        monkeypatch.setattr(
            engine.telemetry, "record_event_quietly",
            lambda _domain, kind, **kw: self.events.append((kind, kw["payload"])),
        )
        self.monkeypatch = monkeypatch
        self.boot()

    def boot(self) -> None:
        """A fresh engine, as after a restart: only what is on disk survives."""
        self.state = engine._EngineState(config=CONFIG)
        self.monkeypatch.setattr(engine, "_ENGINE_STATE", self.state)

    async def write(self, _uid: str, **kwargs: Any) -> None:
        self.writes.append(kwargs)
        if self.obeys:
            self.set_by_hand(**kwargs)

    def set_by_hand(self, **kwargs: Any) -> None:
        self.unit = replace(self.unit, **{
            k: v for k, v in kwargs.items()
            if v is not None
        })

    def run(self, minutes: int) -> None:
        for _ in range(minutes):
            asyncio.run(engine._tick(CONFIG, self.state))
            self.now += timedelta(minutes=1)

    def app_change(self, fail: bool = False, **change: Any) -> None:
        async def scenario() -> None:
            async with engine.manual_change(UID, **change):
                if fail:
                    raise RuntimeError("cloud down")
                self.set_by_hand(**change)

        asyncio.run(scenario())

    def resume(self) -> bool:
        return asyncio.run(engine.resume_unit(UID))[0]

    @property
    def override(self) -> Optional[Dict[str, Any]]:
        return engine.get_override(UID, self.schedules.get(UID, []))


@pytest.fixture
def house(monkeypatch: pytest.MonkeyPatch) -> House:
    return House(monkeypatch)


def test_the_rule_writes_and_is_never_mistaken_for_a_person(house: House) -> None:
    house.run(100)
    assert len(house.writes) >= 5
    assert house.override is None and house.events == []


def test_an_app_change_holds_until_the_next_entry_which_then_applies(house: House) -> None:
    house.run(5)
    house.app_change(set_temperature=17.0)
    before = len(house.writes)
    assert house.override["source"] == "app"
    assert house.override["until"] == START.replace(hour=14).isoformat()

    house.run(110)  # up to 13:55, seven nudge intervals
    assert len(house.writes) == before and house.unit.set_temperature == 17.0

    house.run(6)  # 14:00 fires
    assert house.writes[before]["set_temperature"] == 21.0
    assert house.override is None
    assert house.events[-1] == ("override_end", {"reason": "schedule"})
    house.run(20)  # and the rule steers from there
    assert house.unit.set_temperature > 21.0


@pytest.mark.parametrize("change", [{"set_temperature": 17.0}, {"operation_mode": "Cool"}])
def test_a_change_on_the_remote_is_found_and_held(house: House, change: Dict[str, Any]) -> None:
    house.run(5)
    house.set_by_hand(**change)
    before = len(house.writes)
    house.run(60)
    assert house.override["source"] == "remote"
    assert len(house.writes) == before
    assert [kind for kind, _ in house.events] == ["override_start"]


def test_a_command_the_unit_ignored_or_rounded_is_not_an_override(house: House) -> None:
    house.obeys = False
    house.run(60)
    assert house.writes and house.override is None

    house.obeys = True
    house.schedules[UID] = [_entry("13:05", set_temperature=21.3)]
    house.run(6)
    house.unit = replace(house.unit, set_temperature=21.5)  # the unit's own half-degree step
    house.run(5)
    assert house.override is None


def test_a_read_straight_after_a_write_is_not_judged(house: House) -> None:
    """The cloud can echo a command and then report an older state for a moment."""
    house.run(5)
    asyncio.run(engine._engine_write(house.state, UID, set_temperature=25.0))
    house.unit = replace(house.unit, set_temperature=19.0)
    house.run(1)
    assert house.override is None


def test_resume_gives_the_unit_back_on_the_next_tick(house: House) -> None:
    house.run(5)
    house.app_change(set_temperature=17.0)
    house.run(5)
    before = len(house.writes)
    assert house.resume() is True
    assert house.override is None
    assert house.writes[before]["power"] is True and house.writes[before]["set_temperature"] == 21.0
    house.run(10)
    assert house.override is None
    assert house.resume() is False


def test_an_override_survives_a_restart_and_a_change_made_meanwhile_is_found(house: House) -> None:
    house.run(5)
    house.app_change(set_temperature=17.0)
    house.boot()
    before = len(house.writes)
    assert house.override["source"] == "app"
    house.run(20)
    assert len(house.writes) == before

    house.resume()
    house.run(5)
    house.set_by_hand(set_temperature=28.0)  # on the remote, with the app down
    house.boot()
    house.run(1)
    assert house.override["source"] == "remote"


def test_an_entry_missed_while_the_app_was_down_still_ends_it(house: House) -> None:
    house.run(5)
    house.app_change(set_temperature=17.0)
    house.now = START.replace(hour=15)
    house.boot()
    house.run(1)
    assert house.override is None
    assert house.events[-1] == ("override_end", {"reason": "schedule_passed"})


def test_a_unit_with_no_schedule_holds_with_no_end_time(house: House) -> None:
    house.schedules = {}
    house.run(5)
    house.app_change(set_temperature=17.0)
    house.run(60 * 24)
    assert house.override["until"] is None and house.unit.set_temperature == 17.0


def test_a_failed_app_write_leaves_the_unit_to_its_rule(house: House) -> None:
    house.run(5)
    with pytest.raises(RuntimeError):
        house.app_change(fail=True, set_temperature=17.0)
    assert house.override is None


def test_changes_the_rule_does_not_steer_override_nothing(house: House) -> None:
    house.run(5)
    house.app_change(power=True, operation_mode="Heat")  # Home Assistant's power-on
    house.app_change(fan_speed="Two")
    assert house.override is None
    house.rules, house.schedules = {}, {}
    house.app_change(set_temperature=17.0)  # nothing drives the unit
    assert house.override is None


def test_an_unreadable_store_never_blocks_an_app_change(house: House, monkeypatch) -> None:
    def unreadable() -> None:
        raise StoreUnreadableError("locked")

    monkeypatch.setattr(manual, "load_rules", unreadable)
    house.app_change(set_temperature=17.0)
    assert house.unit.set_temperature == 17.0 and house.override is not None


def test_restarting_a_stuck_unit_keeps_the_manual_setpoint(house: House) -> None:
    """The schedule check's power cycle resends its profile; the person's values win."""
    house.run(5)
    house.app_change(set_temperature=17.0)
    request = Request(UID, "Unit A", "12:00", {"power": True, "operation_mode": "Heat", "set_temperature": 21.0})
    asyncio.run(engine._engine_write(house.state, UID, power=False))
    asyncio.run(engine._engine_write(house.state, UID, **request.profile))
    assert house.writes[-2:] == [
        {"power": False}, {"power": True, "operation_mode": "Heat", "set_temperature": 17.0},
    ]


def test_a_steering_write_queued_behind_an_app_change_is_dropped(house: House) -> None:
    house.run(5)
    before = len(house.writes)

    async def scenario() -> None:
        async with engine.manual_change(UID, set_temperature=17.0):
            nudge = asyncio.create_task(
                engine._engine_write(house.state, UID, steering=True, set_temperature=20.5)
            )
            await asyncio.sleep(0)
        await nudge

    asyncio.run(scenario())
    assert len(house.writes) == before


def _off_at(at: str) -> ScheduleEntry:
    return _entry(at, power=False, operation_mode=None, set_temperature=None)


@pytest.mark.parametrize("by", ["app", "remote"])
def test_switching_a_scheduled_on_unit_off_is_held_until_the_next_entry(house: House, by: str) -> None:
    house.run(5)
    before = len(house.writes)
    house.app_change(power=False) if by == "app" else house.set_by_hand(power=False)
    house.run(10)
    assert house.override["source"] == by
    assert house.override["until"] == START.replace(hour=14).isoformat()
    assert len(house.writes) == before

    assert house.resume() is True
    assert house.unit.power is True and house.unit.set_temperature == 21.0
    house.run(10)
    assert house.override is None


@pytest.mark.parametrize("by", ["app", "remote"])
def test_a_unit_the_schedule_has_off_is_overridden_only_while_on(house: House, by: str) -> None:
    def toggle(power: bool) -> None:
        house.app_change(power=power) if by == "app" else house.set_by_hand(power=power)

    house.schedules[UID] = [_off_at("11:00"), _entry("14:00")]
    house.unit = replace(house.unit, power=False)
    house.run(5)
    assert house.override is None and house.writes == []

    toggle(True)
    house.run(5)
    assert house.override["source"] == by
    toggle(False)
    house.run(5)
    assert house.override is None
    assert house.events[-1] == ("override_end", {"reason": "restored"})

    toggle(True)
    house.run(5)
    assert house.resume() is True
    assert house.writes[-1] == {"power": False} and house.override is None


@pytest.mark.parametrize("obeys", [True, False])
def test_the_engines_own_power_writes_are_never_an_override(house: House, obeys: bool) -> None:
    house.run(5)
    house.obeys = obeys
    house.schedules[UID] = [_off_at("12:10"), _entry("12:30")]
    house.run(60)
    assert [w["power"] for w in house.writes if "power" in w] == [False, True]
    assert house.override is None and house.events == []


def test_a_unit_already_off_when_first_read_differs_from_its_schedule(house: House) -> None:
    house.unit = replace(house.unit, power=False)
    house.run(1)
    assert house.override["source"] == "remote"


def test_a_rule_without_a_schedule_leaves_power_to_the_person(house: House) -> None:
    house.schedules = {}
    house.run(5)
    house.app_change(power=False)
    house.run(5)
    house.set_by_hand(power=True)
    house.run(5)
    house.set_by_hand(power=False)
    house.run(5)
    assert house.override is None


@pytest.mark.parametrize("fan", ["Three", None])
def test_fan_speed_counts_only_when_the_schedule_sets_it(house: House, fan: Optional[str]) -> None:
    house.schedules[UID] = [_entry("12:05", fan_speed=fan)]
    house.run(20)
    assert house.override is None
    house.set_by_hand(fan_speed="One")
    house.run(5)
    assert (house.override is not None) is (fan is not None)


def test_a_refused_resume_keeps_the_override(house: House, monkeypatch: pytest.MonkeyPatch) -> None:
    house.run(5)
    house.app_change(power=False)

    async def refused(_uid: str, **_kw: Any) -> None:
        raise RuntimeError("cloud down")

    monkeypatch.setattr(engine, "_write_unit", refused)
    with pytest.raises(RuntimeError):
        house.resume()
    assert house.override["source"] == "app"


def test_an_unreadable_record_starts_empty(tmp_path) -> None:
    path = OverrideTracker().path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"unit-a": {"known": 3}}', encoding="utf-8")
    assert OverrideTracker().active(UID) is None

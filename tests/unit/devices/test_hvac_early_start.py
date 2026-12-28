"""Solar turn on: an off unit starts ahead of its schedule on sustained surplus.

The engine is driven tick by tick with the unit reads, the surplus and the
writes all faked, so no real unit is touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

import app.webapp.automation as engine
from src._schedule_store import DailyFireLatch
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.hvac_automation import (
    BoostCoordinatorConfig,
    ScheduleEntry,
    TempRule,
)
from src.devices.hvac.hvac_early_start import (
    AVERAGE_WINDOW_S,
    EARLY_START_LATCH_POLICY,
    SurplusAverage,
    early_start_entry,
    upcoming_on_entry,
)
from src.devices.hvac.hvac_idle import IdleConfig
from src.devices.hvac.hvac_verify import VerifyConfig
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

NOON = datetime(2026, 1, 14, 12, 0, tzinfo=HOME_TZ)
SETTLE_S = 300
RULE = TempRule(
    enabled=True, heat_target=18.0, boost_enabled=True, boost_offset_c=2.0,
    early_start_enabled=True,
)


def _entry(at: str, power: bool = True, **over: Any) -> ScheduleEntry:
    return ScheduleEntry(
        id=f"s-{at.replace(':', '')}", time=at, power=power, operation_mode="Heat",
        set_temperature=18.0, fan_speed="Two", vane_vertical_direction="Auto", **over,
    )


def _unit(uid: str = "u1", power: bool = False) -> DeviceInfo:
    return DeviceInfo(
        unit_id=uid, name=f"Unit {uid}", building="Home", power=power, operation_mode="Heat",
        room_temperature=16.0, set_temperature=17.0, fan_speed="Auto",
    )


# ------------------------------------------------------------------ the rule
def _candidate(**over: Any) -> Optional[ScheduleEntry]:
    kw: Dict[str, Any] = {
        "unit": _unit(), "rule": RULE, "entries": [_entry("13:30")], "now": NOON,
        "average_surplus_w": 1500.0, "surplus_on_w": 1500.0, "started_today": False,
    }
    return early_start_entry(**{**kw, **over})


def test_a_unit_due_within_two_hours_is_a_candidate():
    assert _candidate() == _entry("13:30")
    assert _candidate(entries=[_entry("14:00")]) is not None


@pytest.mark.parametrize("over", [
    {"entries": [_entry("15:00")]},
    {"entries": []},
    {"entries": [_entry("13:30", enabled=False)]},
    {"entries": [_entry("13:30", days=["sun"])]},
    {"unit": _unit(power=True)},
    {"unit": replace(_unit(), power=None)},
    {"unit": replace(_unit(), reachable=False)},
    {"rule": None},
    {"rule": replace(RULE, early_start_enabled=False)},
    {"rule": replace(RULE, enabled=False)},
    {"average_surplus_w": 1499.0},
    {"average_surplus_w": None},
    {"started_today": True},
])
def test_a_missing_condition_refuses_the_start(over):
    assert _candidate(**over) is None


def test_an_off_entry_before_the_on_entry_refuses_the_start():
    # It would switch the unit off and on again: one more compressor cycle.
    assert upcoming_on_entry([_entry("13:30"), _entry("13:00", power=False)], NOON) is None
    assert upcoming_on_entry([_entry("13:30"), _entry("13:30", power=False)], NOON) is None
    assert upcoming_on_entry([_entry("13:30"), _entry("20:00", power=False)], NOON) is not None


def test_an_entry_after_midnight_is_not_later_today():
    late = datetime(2026, 1, 14, 23, 0, tzinfo=HOME_TZ)
    assert upcoming_on_entry([_entry("00:30")], late) is None


# --------------------------------------------------------------- the average
def test_the_average_is_unknown_until_the_window_is_covered():
    average = SurplusAverage()
    for at in range(0, 900, 60):
        average.add(float(at), 3000.0)
        assert average.value(float(at)) is None
    average.add(900.0, 0.0)
    assert average.value(900.0) == pytest.approx(3000.0 * 15 / 16)


def test_old_readings_leave_the_average():
    average = SurplusAverage()
    for at in range(0, 2400, 60):
        average.add(float(at), 5000.0 if at < 1200 else 1000.0)
    assert average.value(2340.0) == 1000.0


def test_a_silent_meter_breaks_the_average():
    average = SurplusAverage()
    for at in range(0, 960, 60):
        average.add(float(at), 3000.0)
    average.add(960.0, None)
    assert average.value(960.0) == 3000.0  # one missed read is not a gap
    assert average.value(1300.0) is None
    average.add(1300.0, 3000.0)
    assert average.value(1300.0) is None  # starts over


# ---------------------------------------------------------------- the engine
class _House:
    """Fake units, clock and meter; a write changes the unit it names."""

    def __init__(self, monkeypatch, units: List[DeviceInfo], entries: Dict[str, list]) -> None:
        self.units = {u.unit_id: u for u in units}
        # The schedule has every unit off until its on-entry; without that an
        # off unit is one a person switched off, which never starts early.
        entries = {uid: [_entry("09:00", power=False), *own] for uid, own in entries.items()}
        self.surplus: Optional[float] = 3000.0
        self.at = 0.0
        self.writes: List[Dict[str, Any]] = []
        self.events: List[tuple] = []
        self.fail = False
        self.state = engine._EngineState()
        self.config = engine.AutomationConfig(
            verify=replace(VerifyConfig(), enabled=False),
            idle=replace(IdleConfig(), enabled=False),
        )
        house = self

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):  # noqa: ANN001
                return NOON + timedelta(seconds=house.at)

        async def fetch() -> List[DeviceInfo]:
            return list(house.units.values())

        async def energy() -> SimpleNamespace:
            return SimpleNamespace(pv_surplus_w=house.surplus, as_of=str(house.at))

        async def write(uid: str, **kwargs: Any) -> None:
            if house.fail:
                raise RuntimeError("cloud down")
            house.writes.append({"at": house.at, "uid": uid, **kwargs})
            fields = {k: v for k, v in kwargs.items() if k in ("power", "operation_mode", "set_temperature", "fan_speed") and v is not None}
            house.units[uid] = replace(house.units[uid], **fields)

        monkeypatch.setattr(engine, "datetime", _Clock)
        monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: 10_000.0 + house.at, time=lambda: 0.0))
        monkeypatch.setattr(engine, "fetch_units", fetch)
        monkeypatch.setattr(engine, "fetch_energy_state", energy)
        monkeypatch.setattr(engine, "_write_unit", write)
        monkeypatch.setattr(engine, "load_rules", lambda: {uid: RULE for uid in house.units})
        monkeypatch.setattr(engine, "load_schedules", lambda: entries)
        monkeypatch.setattr(
            engine, "load_boost_config", lambda: BoostCoordinatorConfig(settle_interval_s=SETTLE_S)
        )
        monkeypatch.setattr(
            engine.telemetry, "record_event_quietly",
            lambda domain, kind, **kw: house.events.append((kind, kw)),
        )

    def run(self, minutes: int) -> None:
        for _ in range(minutes):
            asyncio.run(engine._tick(self.config, self.state))
            self.at += 60

    def starts(self) -> List[Dict[str, Any]]:
        return [w for w in self.writes if w.get("power") is True]


def test_a_unit_starts_after_the_window_with_its_scheduled_profile(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    house = _House(monkeypatch, [_unit()], {"u1": [_entry("13:30")]})
    house.run(15)
    assert house.writes == []
    house.run(1)

    start, boost = house.writes
    assert start == {
        "at": AVERAGE_WINDOW_S, "uid": "u1", "power": True, "operation_mode": "Heat",
        "set_temperature": 18.0, "fan_speed": "Two",
        "vane_vertical_direction": "Auto", "vane_horizontal_direction": None,
    }
    assert boost["set_temperature"] == 20.0 and "power" not in boost
    assert house.state.boost_active["u1"] is True

    rows = [kw for kind, kw in house.events if kind == "early_start"]
    assert len(rows) == 1 and rows[0]["entity_id"] == "u1"
    assert rows[0]["payload"] == {
        "unit": "Unit u1", "avg_surplus_w": 3000,
        "scheduled_time": "13:30", "schedule_id": "s-1330",
    }
    lines = [r.getMessage() for r in caplog.records if "started early" in r.getMessage()]
    assert len(lines) == 1
    assert "'Unit u1'" in lines[0] and "3000W" in lines[0] and "13:30" in lines[0]


def test_an_entry_three_hours_away_does_not_start(monkeypatch):
    house = _House(monkeypatch, [_unit()], {"u1": [_entry("15:00")]})
    house.run(30)
    assert house.writes == []


def test_a_second_start_the_same_day_is_refused_even_after_a_restart(monkeypatch):
    house = _House(monkeypatch, [_unit()], {"u1": [_entry("13:30")]})
    house.run(16)
    assert len(house.starts()) == 1
    house.units["u1"] = _unit()  # the owner switches it off
    house.run(20)
    assert len(house.starts()) == 1

    house.state = engine._EngineState()  # a restart reads the day back from disk
    house.run(20)
    assert len(house.starts()) == 1
    latch = DailyFireLatch(EARLY_START_LATCH_POLICY)
    assert latch.fired("u1", "2026-01-14") and not latch.fired("u1", "2026-01-15")


def test_two_candidates_start_one_settle_interval_apart(monkeypatch):
    entries = {"u1": [_entry("13:30")], "u2": [_entry("13:30")]}
    house = _House(monkeypatch, [_unit("u2"), _unit("u1")], entries)
    house.run(30)
    assert [(w["uid"], w["at"]) for w in house.starts()] == [
        ("u1", AVERAGE_WINDOW_S), ("u2", AVERAGE_WINDOW_S + SETTLE_S),
    ]


@pytest.mark.parametrize("surplus,reason", [(0.0, "shed_sequential"), (-3000.0, "shed_deficit")])
def test_falling_surplus_ends_the_boost_and_keeps_the_unit_on(monkeypatch, surplus, reason):
    house = _House(monkeypatch, [_unit()], {"u1": [_entry("13:30")]})
    house.run(16)
    house.surplus = surplus
    house.run(100)  # past the scheduled entry

    assert house.state.boost_active["u1"] is False
    assert [kw["payload"]["reason"] for kind, kw in house.events if kind == "boost_stop"] == [reason]
    assert house.units["u1"].power is True
    assert not [w for w in house.writes if w.get("power") is False]
    # The schedule takes over at its own time.
    assert [w["at"] for w in house.starts()] == [AVERAGE_WINDOW_S, 5400.0]


def test_a_unit_without_boost_starts_and_still_holds_the_next_one_back(monkeypatch):
    entries = {"u1": [_entry("13:30")], "u2": [_entry("13:30")]}
    house = _House(monkeypatch, [_unit("u1"), _unit("u2")], entries)
    rule = replace(RULE, boost_enabled=False)
    monkeypatch.setattr(engine, "load_rules", lambda: {"u1": rule, "u2": rule})
    house.run(22)
    assert [w["at"] for w in house.starts()] == [AVERAGE_WINDOW_S, AVERAGE_WINDOW_S + SETTLE_S]
    assert not any(house.state.boost_active.values())


def test_a_failed_start_does_not_spend_the_day(monkeypatch):
    house = _House(monkeypatch, [_unit()], {"u1": [_entry("13:30")]})
    house.fail = True
    house.run(16)
    assert not house.state.boost_active.get("u1")
    assert not [e for e in house.events if e[0] == "early_start"]
    house.fail = False
    house.run(1)
    assert len(house.starts()) == 1


# ------------------------------------------------------------- stored rules
def test_a_stored_rule_without_the_switch_takes_it_from_its_boost(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({
        "on": {"enabled": True, "boost_enabled": True},
        "off": {"enabled": True, "boost_enabled": False},
        "never": {"enabled": True},
        "chosen": {"enabled": True, "boost_enabled": True, "early_start_enabled": False},
    }), encoding="utf-8")
    rules = hvac.load_rules(path)
    assert {uid: r.early_start_enabled for uid, r in rules.items()} == {
        "on": True, "off": False, "never": False, "chosen": False,
    }
    # Any save writes the value out, so a later boost change no longer moves it.
    hvac.set_rule("on", replace(rules["on"], boost_enabled=False), path)
    assert hvac.load_rules(path)["on"].early_start_enabled is True
    assert all("early_start_enabled" in raw for raw in json.loads(path.read_text(encoding="utf-8")).values())


def test_an_older_preset_reads_like_the_live_rules():
    raw = {
        "rules": {"u1": {"enabled": True, "boost_enabled": True, "boost_offset_c": 2.0}},
        "schedules": {}, "boost_coordinator": {
            "settle_interval_s": 300, "admission_margin_w": 0.0, "hard_deficit_w": 1000.0,
        },
    }
    stored, imported = presets._stored_settings(raw), presets.parse_settings(raw)
    assert stored.rules["u1"].early_start_enabled is True
    assert imported == stored
    assert presets.parse_settings(stored.to_json()) == stored

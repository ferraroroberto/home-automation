"""The Home Assistant GPS watch source: reading, failure states, display-only."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

import app.webapp.presence_ha_refresher as refresher
import src.presence.ha_watch as ha_watch
from app.webapp.blind_schedules import presence_allows
from app.webapp.presence_automation import _evaluate_current_decision
from src.location_config import LocationConfig
from src.presence import presence_engine
from src.voice.ha_client import HaClientError

TRACKER = "device_tracker.example_watch_location"
BATTERY = "sensor.example_watch_battery"
HOME = LocationConfig(lat=10.0, lon=20.0, label="Home")
FIX_TIME = "2026-01-01T12:00:00+00:00"


def _position(lat: float, lon: float = 20.0, **attrs: Any) -> Dict[str, Any]:
    return {
        "state": "not_home",
        "last_updated": "2030-01-01T00:00:00+00:00",
        "attributes": {
            "latitude": lat,
            "longitude": lon,
            "gps_accuracy": 25,
            "position_timestamp": FIX_TIME,
            "friendly_name": "Example Watch",
            **attrs,
        },
    }


class _FakeHa:
    """Answers ``state()`` from a dict; an exception value is raised."""

    def __init__(self, states: Dict[str, Any]) -> None:
        self.states = states
        self.asked: list[str] = []

    async def state(self, entity_id: str) -> Dict[str, Any]:
        self.asked.append(entity_id)
        value = self.states.get(entity_id, HaClientError("not found", status=404))
        if isinstance(value, Exception):
            raise value
        return value


def _configure(rows: Any) -> None:
    ha_watch.TRACKERS_PATH.write_text(json.dumps(rows), encoding="utf-8")


@pytest.fixture
def ha(monkeypatch: pytest.MonkeyPatch) -> _FakeHa:
    """One configured watch, reporting home, on a fake Home Assistant."""

    fake = _FakeHa({TRACKER: _position(10.0), BATTERY: {"state": "64"}})
    _configure([{"tracker_entity_id": TRACKER, "battery_entity_id": BATTERY}])
    monkeypatch.setattr(refresher, "HomeAssistantClient", lambda session: fake)
    monkeypatch.setattr(refresher, "load_location_config", lambda: HOME)
    return fake


def _refresh() -> ha_watch.HaReading:
    return asyncio.run(refresher.refresh_ha_once()).readings[0]


def test_a_fix_carries_position_battery_and_the_position_time(ha: _FakeHa) -> None:
    reading = _refresh()

    entity = reading.entity
    assert reading.status == "ok"
    assert entity.entity_id == TRACKER
    assert (entity.latitude, entity.longitude) == (10.0, 20.0)
    assert entity.horizontal_accuracy_m == 25.0
    assert entity.battery_level_pct == 64
    assert entity.last_seen == datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert entity.at_home is True


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (HaClientError("offline"), "unreachable"),
        (HaClientError("not found", status=404), "missing"),
        ({"state": "unavailable", "attributes": {}}, "unavailable"),
        ({"state": "home", "attributes": {}}, "no_coordinates"),
    ],
)
def test_a_failed_read_keeps_the_last_fix_and_never_turns_away(
    ha: _FakeHa, answer: Any, status: str
) -> None:
    ha.states[TRACKER] = answer
    never_fixed = _refresh()
    assert never_fixed.status == status
    assert never_fixed.entity.at_home is None

    ha.states[TRACKER] = _position(10.0)
    _refresh()
    ha.states[TRACKER] = answer
    after_a_fix = _refresh()
    assert after_a_fix.status == status
    assert after_a_fix.entity.at_home is True
    assert after_a_fix.entity.latitude == 10.0


def test_without_home_assistant_settings_the_watch_reports_it(
    ha: _FakeHa, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unconfigured(session: object) -> None:
        raise HaClientError("HA_URL is not configured", status=503)

    monkeypatch.setattr(refresher, "HomeAssistantClient", _unconfigured)

    assert _refresh().status == "not_configured"


@pytest.mark.parametrize("content", [None, "[]", "{}", "not json"])
def test_with_no_tracker_configured_nothing_is_asked(
    monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    if content is not None:
        ha_watch.TRACKERS_PATH.write_text(content, encoding="utf-8")

    def _no_client(session: object) -> None:
        raise AssertionError("Home Assistant must not be asked")

    monkeypatch.setattr(refresher, "HomeAssistantClient", _no_client)

    assert asyncio.run(refresher.refresh_ha_once()).readings == []


def _automation_view() -> tuple:
    """Everything the alarm and blind automation derive from presence."""

    people = presence_engine.load_people()
    roster = presence_engine.remember_known_people(people.keys())
    decisions = tuple(
        _evaluate_current_decision(mode, roster) for mode in ("disarmed", "armed")
    )
    states = [person.state for person in people.values()]
    blinds = tuple(presence_allows(rule, states) for rule in ("home", "away"))
    return people, roster, decisions, blinds


@pytest.mark.parametrize("person_state", ["home", "away"])
def test_the_watch_never_changes_what_automation_sees(
    ha: _FakeHa, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, person_state: str
) -> None:
    monkeypatch.setattr(presence_engine, "AUTOMATION_PATH", tmp_path / "automation.json")
    presence_engine.AUTOMATION_PATH.write_text(
        json.dumps({"auto_arm_enabled": True, "auto_disarm_enabled": True,
                    "arm_away_after_s": 0}),
        encoding="utf-8",
    )
    presence_engine.set_person_state("example-person", person_state)
    without = _automation_view()

    for latitude, at_home in ((11.0, False), (10.0, True)):
        ha.states[TRACKER] = _position(latitude)
        assert _refresh().entity.at_home is at_home
        assert _automation_view() == without


def test_no_automation_module_reads_the_watch() -> None:
    """HVAC, alarm and blind automation have no path to the watch at all."""

    root = Path(__file__).resolve().parents[3]
    modules = [
        root / "src" / "presence" / "presence_engine.py",
        root / "app" / "webapp" / "automation.py",
        root / "app" / "webapp" / "blind_schedules.py",
        *(root / "app" / "webapp").glob("*_automation.py"),
    ]
    for module in modules:
        source = module.read_text(encoding="utf-8")
        assert "ha_watch" not in source and "presence_ha_refresher" not in source, module.name

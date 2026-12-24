"""AC presets over HTTP, and a load against a faked engine and units."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.webapp import automation, hvac_preset_load
from src import telemetry
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.devices.hvac.hvac_verify import Request, VerifyConfig
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

_URL = "/api/hvac/presets"


@pytest.fixture(autouse=True)
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module, name, file in (
        (presets, "PRESETS_PATH", "hvac_presets.json"),
        (hvac, "RULES_PATH", "hvac_rules.json"),
        (hvac, "SCHEDULES_PATH", "hvac_schedules.json"),
        (hvac, "BOOST_CONFIG_PATH", "hvac_boost.json"),
    ):
        monkeypatch.setattr(module, name, tmp_path / file)
    hvac.save_rules({"u1": TempRule(enabled=True, heat_target=20.0)})
    return tmp_path


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """A running engine over two units; reads and writes are faked."""
    world: Dict[str, Any] = {"writes": [], "refuse": set(), "fetch_error": None, "units": [
        DeviceInfo(
            unit_id=uid, name=f"Unit {uid}", building="Home", power=power, operation_mode="Heat",
            room_temperature=19.0, set_temperature=20.0, fan_speed="Auto",
        )
        for uid, power in (("u1", True), ("u2", False))
    ]}

    async def fake_fetch() -> List[DeviceInfo]:
        if world["fetch_error"]:
            raise world["fetch_error"]
        return world["units"]

    async def fake_set(unit_id: str, **kw: Any) -> None:
        if unit_id in world["refuse"]:
            raise RuntimeError("cloud said no")
        world["writes"].append((unit_id, kw["power"]))

    # A grace of two days keeps today's midnight entries due at any hour.
    config = automation.AutomationConfig(
        poll_interval_s=86_400, verify=VerifyConfig(enabled=False)
    )
    world["state"] = automation._EngineState(config=config)
    monkeypatch.setattr(automation, "_ENGINE_STATE", world["state"])
    monkeypatch.setattr(automation, "fetch_devices", fake_fetch)
    monkeypatch.setattr(automation, "set_device_state", fake_set)
    return world


def _plan() -> Dict[str, Any]:
    """u1 stopped and u2 started at midnight, so both have run whatever the hour."""
    settings = presets.AcSettings(
        rules={"u1": TempRule(enabled=True, heat_target=18.0)},
        schedules={
            "u1": [ScheduleEntry(id="off", time="00:00", power=False)],
            "u2": [ScheduleEntry(id="on", time="00:00", operation_mode="Heat")],
        },
    )
    return settings.to_json()


def _import(client: TestClient, name: str = "Winter") -> str:
    body = client.post(_URL, json={"name": name, "settings": _plan()}).json()
    return next(p["id"] for p in body["presets"] if p["name"] == name)


def test_save_lists_the_preset_as_loaded_until_a_unit_is_edited(client: TestClient) -> None:
    assert client.get(_URL).json() == {"presets": [], "loaded_id": None, "edited": False}
    body = client.post(_URL, json={"name": "Base"}).json()
    (preset,) = body["presets"]
    assert (preset["name"], preset["units"], preset["schedules"]) == ("Base", 1, 0)
    assert (body["loaded_id"], body["edited"]) == (preset["id"], False)

    client.put("/api/units/u1/rule", json={"enabled": True, "heat_target": 21.0})
    assert client.get(_URL).json()["edited"] is True
    (event,) = telemetry.read_events(domain="hvac", event_type="settings_edit")
    assert event["entity_id"] == "u1"


def test_an_export_can_be_imported_and_a_malformed_one_writes_nothing(
    client: TestClient, stores: Path
) -> None:
    preset_id = _import(client)
    exported = client.get(f"{_URL}/{preset_id}").json()
    assert exported["label"] == "Winter"
    assert client.post(_URL, json={"name": "Copy", "settings": exported}).status_code == 200

    before = (stores / "hvac_presets.json").read_bytes()
    exported["rules"]["u1"]["heat_target"] = "warm"
    refused = client.post(_URL, json={"name": "Bad", "settings": exported})
    assert refused.status_code == 400 and "rules.u1.heat_target" in refused.json()["detail"]
    assert (stores / "hvac_presets.json").read_bytes() == before


def test_rename_overwrite_delete_and_a_missing_preset(client: TestClient) -> None:
    preset_id = _import(client)
    body = client.put(f"{_URL}/{preset_id}", json={"name": "Cold"}).json()
    assert body["presets"][0]["name"] == "Cold" and body["loaded_id"] is None
    body = client.put(f"{_URL}/{preset_id}", json={"from_current": True}).json()
    assert body["loaded_id"] == preset_id and body["edited"] is False
    assert client.delete(f"{_URL}/{preset_id}").json()["presets"] == []
    for call in (client.delete, client.get):
        assert call(f"{_URL}/{preset_id}").status_code == 404


def test_a_load_switches_the_units_and_records_it(client: TestClient, engine: Dict) -> None:
    preset_id = _import(client)
    preview = client.get(f"{_URL}/{preset_id}/switches").json()
    assert [(s["name"], s["action"]) for s in preview["switches"]] == [
        ("Unit u1", "off"), ("Unit u2", "on"),
    ]
    assert engine["writes"] == [] and hvac.load_rules()["u1"].heat_target == 20.0

    body = client.post(f"{_URL}/{preset_id}/load").json()
    assert engine["writes"] == [("u1", False), ("u2", True)]
    assert hvac.load_rules()["u1"].heat_target == 18.0
    assert (body["loaded_id"], body["edited"]) == (preset_id, False)
    (event,) = telemetry.read_events(domain="hvac", event_type="preset_load")
    assert event["payload"]["preset"] == "Winter"
    assert event["payload"]["switched"] == {"u1": "off", "u2": "on"}
    assert event["payload"]["hash"] != event["payload"]["previous_hash"]


def test_a_new_plans_entry_is_not_skipped_for_sharing_an_id_that_ran_today(
    client: TestClient, engine: Dict
) -> None:
    today = datetime.now(HOME_TZ).date().isoformat()
    latch = engine["state"].latch
    for key in ("u1:off", "u2:on", "u1:later"):
        latch.mark(key, today)
    engine["refuse"] = {"u2"}

    body = client.post(f"{_URL}/{_import(client)}/load").json()
    assert [s["name"] for s in body["switches"] if s["failed"]] == ["Unit u2"]
    # u1's stop was applied by the load; u2's start was refused, so the engine
    # still owes it; an id the new plan does not hold is free again.
    assert list(latch.days) == ["u1:off"]


def test_units_that_cannot_be_read_leave_the_old_plan_in_use(
    client: TestClient, engine: Dict
) -> None:
    preset_id = _import(client)
    engine["fetch_error"] = RuntimeError("cloud down")
    assert client.get(f"{_URL}/{preset_id}/switches").status_code == 502
    assert client.post(f"{_URL}/{preset_id}/load").status_code == 502
    assert hvac.load_rules()["u1"].heat_target == 20.0
    assert telemetry.read_events(domain="hvac", event_type="preset_load") == []


@pytest.mark.parametrize("kind", ["verify_tasks", "idle_tasks"])
def test_a_power_cycle_under_way_cannot_undo_the_load(
    kind: str, client: TestClient, engine: Dict
) -> None:
    """The old plan's cycle has sent its off and would send its on after the load."""
    preset_id, state = _import(client), engine["state"]

    async def scenario() -> None:
        async def cycle() -> None:
            await asyncio.sleep(0.05)
            await automation._write_unit("u1", power=True)

        task = asyncio.create_task(cycle())
        getattr(state, kind)["u1"] = task
        state.pending.add(Request("u1", "Unit u1", "08:00", {"power": True}), time.time())
        engine["units"][0].power = False  # what a read inside the cycle sees
        await asyncio.sleep(0)
        await hvac_preset_load.load(preset_id)
        await asyncio.sleep(0.1)
        assert task.cancelled()

    asyncio.run(scenario())
    assert ("u1", True) not in engine["writes"]
    if kind == "verify_tasks":  # nor can a restart bring the old check back
        assert "u1" not in state.pending.entries()


def test_a_load_that_fails_gives_the_old_plan_its_check_back(
    client: TestClient, engine: Dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    preset_id, state = _import(client), engine["state"]
    resumed: List[Any] = []
    monkeypatch.setattr(automation, "resume_checks", resumed.append)

    def refuse(_preset_id: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(presets, "load_preset", refuse)
    with pytest.raises(OSError):
        asyncio.run(hvac_preset_load.load(preset_id))
    assert resumed == [state] and engine["writes"] == []


def test_the_engine_never_ticks_during_a_load(
    client: TestClient, engine: Dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    preset_id, seen = _import(client), []

    async def tick(_config: Any, _state: Any) -> None:
        seen.append(hvac.load_rules()["u1"].heat_target)

    async def scenario() -> None:
        reading, go_on = asyncio.Event(), asyncio.Event()

        async def slow_fetch() -> List[DeviceInfo]:
            reading.set()
            await go_on.wait()
            return engine["units"]

        monkeypatch.setattr(automation, "fetch_devices", slow_fetch)
        loading = asyncio.create_task(hvac_preset_load.load(preset_id))
        await reading.wait()
        ticking = asyncio.create_task(automation._tick_alone(engine["state"].config, engine["state"]))
        await asyncio.sleep(0.02)
        assert seen == []  # the load is under way, so the tick waits
        go_on.set()
        await asyncio.gather(loading, ticking)

    monkeypatch.setattr(automation, "_tick", tick)
    asyncio.run(scenario())
    assert seen == [18.0]


def test_with_the_engine_off_a_load_only_writes_the_settings(client: TestClient) -> None:
    preset_id = _import(client)
    body = client.post(f"{_URL}/{preset_id}/load").json()
    assert (body["engine_running"], body["switches"]) == (False, [])
    assert hvac.load_rules()["u1"].heat_target == 18.0


def test_a_client_that_does_not_send_weekend_targets_does_not_clear_them(
    client: TestClient,
) -> None:
    url = "/api/units/u1/rule"
    client.put(url, json={"enabled": True, "heat_target": 18.0, "weekend_heat_target": 19.0})
    client.put(url, json={"enabled": True, "heat_target": 18.5})
    body = client.get(url).json()
    assert (body["heat_target"], body["weekend_heat_target"]) == (18.5, 19.0)
    client.put(url, json={"enabled": True, "heat_target": 18.5, "weekend_heat_target": None})
    assert client.get(url).json()["weekend_heat_target"] is None


def test_a_description_is_listed_edited_exported_imported_and_kept_on_overwrite(
    client: TestClient,
) -> None:
    preset_id = _import(client)
    assert client.get(_URL).json()["presets"][0]["description"] == ""

    body = client.put(f"{_URL}/{preset_id}", json={"description": "Made-up purpose"}).json()
    assert body["presets"][0]["description"] == "Made-up purpose"
    assert body["presets"][0]["name"] == "Winter"
    # Editing the words is no edit of the plan.
    assert client.put(f"{_URL}/{preset_id}", json={"name": "Cold"}).json()["presets"][0][
        "description"] == "Made-up purpose"

    body = client.put(f"{_URL}/{preset_id}", json={"from_current": True}).json()
    assert body["presets"][0]["description"] == "Made-up purpose" and body["edited"] is False

    exported = client.get(f"{_URL}/{preset_id}").json()
    assert exported["description"] == "Made-up purpose"
    copy = client.post(
        _URL, json={"name": "Copy", "description": exported["description"], "settings": exported}
    ).json()
    assert {p["name"]: p["description"] for p in copy["presets"]}["Copy"] == "Made-up purpose"

    assert client.put(f"{_URL}/{preset_id}", json={"description": ""}).json()["presets"][0][
        "description"] == ""
    too_long = client.put(f"{_URL}/{preset_id}", json={"description": "x" * 1001})
    assert too_long.status_code == 400 and "description" in too_long.json()["detail"]


def test_a_page_from_an_older_build_keeps_solar_turn_on(client: TestClient) -> None:
    url = "/api/units/u1/rule"
    client.put(url, json={"enabled": True, "early_start_enabled": True})
    client.put(url, json={"enabled": True, "heat_target": 19.0})
    assert client.get(url).json()["early_start_enabled"] is True
    client.put(url, json={"enabled": True, "early_start_enabled": False})
    assert client.get(url).json()["early_start_enabled"] is False

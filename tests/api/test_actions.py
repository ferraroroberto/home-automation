"""``POST /api/actions/{action_id}`` — the generalized action alias (issue #641)."""

from __future__ import annotations

import re
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.webapp.actions_registry import ACTIONS, DESCRIPTIONS
from src.devices.hvac.melcloud_client import DeviceInfo
from src.devices.tuya.blind_automation import BlindOutcome
from src.quick_action_config import QuickActionsConfig
from src.security.risco_client import RiscoCommandError, SecurityState

# Issue #831: the real plug device id / climate entity are household-
# identifying and live only in gitignored config/quick_actions.json — tests
# bind their own fake values instead of asserting against real ones.
_TEST_PLUG_DEVICE_ID = "test-plug-device-id"
_TEST_AC_CLIMATE_ENTITY = "climate.test_unit"
_TEST_KITCHEN_BLINDS = ("test-kitchen-blind-a", "test-kitchen-blind-b")


@pytest.fixture(autouse=True)
def _configured_quick_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.webapp.actions_registry as registry

    monkeypatch.setattr(
        registry,
        "_quick_actions_config",
        QuickActionsConfig(
            plug_device_id=_TEST_PLUG_DEVICE_ID,
            ac_climate_entity=_TEST_AC_CLIMATE_ENTITY,
            kitchen_blind_device_ids=_TEST_KITCHEN_BLINDS,
        ),
    )


def test_unknown_action_id_is_404(client: TestClient) -> None:
    resp = client.post("/api/actions/does_not_exist")
    assert resp.status_code == 404
    assert "does_not_exist" in resp.json()["detail"]


def test_alarm_action_wraps_control_system_with_same_side_effects(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``alarm_arm`` has the same effect as ``POST /api/security/arm``: the panel
    state changes, the presence engine sees a manual action, and the alarm
    activity log gets an entry tagged with the calling actor. Both routes go
    through the shared ``perform_manual_alarm_action`` in ``alarm_notify``.
    """
    import app.webapp.alarm_notify as alarm_notify

    state = SecurityState(reachable=True, label="Armed", mode="armed")

    async def fake_control_system(action: str) -> SecurityState:
        assert action == "arm"
        return state

    manual_calls: List[str] = []
    recorded: List[Dict[str, Any]] = []

    async def fake_record_alarm_action(*, actor=None, outcome=None, **kwargs) -> None:
        recorded.append({"actor": actor, "outcome": outcome})

    monkeypatch.setattr(alarm_notify, "control_system", fake_control_system)
    monkeypatch.setattr(alarm_notify, "note_manual_alarm_action", manual_calls.append)
    monkeypatch.setattr(alarm_notify, "record_alarm_action", fake_record_alarm_action)

    resp = client.post(
        "/api/actions/alarm_arm", headers={"X-Automation-Source": "streamdeck"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body == {"action_id": "alarm_arm", "ok": True, "action": "arm", "mode": "armed", "label": "Armed"}
    assert manual_calls == ["arm"]
    assert recorded == [{"actor": "streamdeck", "outcome": "ok"}]


def test_alarm_action_error_maps_to_502_and_records_error_outcome(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.alarm_notify as alarm_notify

    async def fake_control_system(action: str) -> SecurityState:
        raise RiscoCommandError("panel rejected the command")

    recorded: List[Dict[str, Any]] = []

    async def fake_record_alarm_action(*, actor=None, outcome=None, **kwargs) -> None:
        recorded.append({"actor": actor, "outcome": outcome})

    monkeypatch.setattr(alarm_notify, "control_system", fake_control_system)
    monkeypatch.setattr(alarm_notify, "record_alarm_action", fake_record_alarm_action)

    resp = client.post("/api/actions/alarm_disarm")

    assert resp.status_code == 502
    assert "panel rejected" in resp.json()["detail"]
    assert recorded == [{"actor": "external", "outcome": "error"}]


@pytest.mark.parametrize("action_id,expected_on", [("plug_on", True), ("plug_off", False)])
def test_plug_action_wraps_set_switch_on_the_bound_device(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action_id: str, expected_on: bool
) -> None:
    import app.webapp.actions_registry as registry

    calls: List[tuple[str, bool]] = []

    def fake_set_switch(device_id: str, on: bool) -> Dict[str, Any]:
        calls.append((device_id, on))
        return {}

    monkeypatch.setattr(registry, "set_switch", fake_set_switch)

    resp = client.post(f"/api/actions/{action_id}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["switch_on"] is expected_on
    assert calls == [(_TEST_PLUG_DEVICE_ID, expected_on)]


@pytest.mark.parametrize("action_id,expected_mode", [("ac_on", "cool"), ("ac_off", "off")])
def test_ac_action_calls_set_hvac_mode(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, action_id: str, expected_mode: str
) -> None:
    """``climate.turn_on``/``turn_off`` 500 on this MELCloud-via-HA integration
    (found via live testing against the real device, issue #641) — the AC
    actions go through ``climate.set_hvac_mode`` with a fixed target mode
    instead.
    """
    import app.webapp.actions_registry as registry

    calls: List[tuple[str, str, str, Dict[str, Any]]] = []

    class FakeHaClient:
        def __init__(self, session) -> None:
            self.session = session

        async def call_service(self, domain: str, service: str, entity_id: str, **fields: Any) -> None:
            calls.append((domain, service, entity_id, fields))

    monkeypatch.setattr(registry, "HomeAssistantClient", FakeHaClient)

    resp = client.post(f"/api/actions/{action_id}")

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert calls == [
        ("climate", "set_hvac_mode", _TEST_AC_CLIMATE_ENTITY, {"hvac_mode": expected_mode})
    ]


def _ac_unit(unit_id: str, name: str, **fields: Any) -> DeviceInfo:
    base: Dict[str, Any] = dict(
        unit_id=unit_id, name=name, building="Fixture", power=False, operation_mode="Cool",
        room_temperature=24.0, set_temperature=24.0, fan_speed="Auto",
        operation_modes=["Heat", "Cool"], temp_step=0.5,
        temp_ranges={"Heat": (10.0, 31.0), "Cool": (16.0, 31.0)},
    )
    return DeviceInfo(**{**base, **fields})


_AC_UNITS = [_ac_unit("test-unit-office", "Test Office"), _ac_unit("test-unit-bed", "Test Bedroom")]


_OFFLINE_AC: set[str] = set()


# Autouse so no test of this file (the manifest reads included) reaches MELCloud.
@pytest.fixture(autouse=True)
def ac_units(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Two test units; the recorded ``set_device_state`` writes. Nothing reaches MELCloud."""
    import app.webapp.actions_registry as registry

    writes: List[Dict[str, Any]] = []

    async def fake_fetch_devices() -> List[DeviceInfo]:
        return list(_AC_UNITS)

    async def fake_set_device_state(unit_id: str, **kwargs: Any) -> DeviceInfo:
        writes.append({"unit_id": unit_id, **kwargs})
        if unit_id in _OFFLINE_AC:
            raise RuntimeError("unit offline")
        return next(u for u in _AC_UNITS if u.unit_id == unit_id)

    _OFFLINE_AC.clear()
    monkeypatch.setattr(registry, "fetch_devices", fake_fetch_devices)
    monkeypatch.setattr(registry, "set_device_state", fake_set_device_state)
    monkeypatch.setattr(registry, "load_display_names", lambda: {})
    return writes


def test_ac_one_room_on_switches_only_that_unit(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac", json={"target": "test office", "power": "on"})

    assert resp.status_code == 200
    body = resp.json()
    assert (body["ok"], body["changed"], body["failed"], body["units"]) == (True, 1, 0, ["Test Office"])
    assert ac_units == [
        {"unit_id": "test-unit-office", "power": True, "operation_mode": None, "set_temperature": None}
    ]


def test_ac_one_room_off_switches_only_that_unit(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac", json={"target": "Test Bedroom", "power": "off"})

    assert resp.status_code == 200
    assert [w["unit_id"] for w in ac_units] == ["test-unit-bed"]
    assert ac_units[0]["power"] is False


def test_ac_sets_temperature_and_mode_on_one_unit(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post(
        "/api/actions/ac", json={"target": "Test Office", "power": "on", "mode": "heat", "temperature": 21.5}
    )

    assert resp.status_code == 200
    assert ac_units == [
        {"unit_id": "test-unit-office", "power": True, "operation_mode": "Heat", "set_temperature": 21.5}
    ]


def test_ac_temperature_alone_turns_an_off_unit_on(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac", json={"target": "Test Office", "temperature": 24})

    assert resp.status_code == 200
    assert ac_units == [
        {"unit_id": "test-unit-office", "power": True, "operation_mode": None, "set_temperature": 24}
    ]


def test_ac_explicit_off_with_a_temperature_stays_off(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac", json={"target": "Test Office", "power": "off", "temperature": 24})

    assert resp.status_code == 200
    assert ac_units[0]["power"] is False


def test_ac_all_writes_every_unit(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac", json={"target": "all", "power": "off"})

    assert resp.status_code == 200
    assert resp.json()["changed"] == 2
    assert sorted(w["unit_id"] for w in ac_units) == ["test-unit-bed", "test-unit-office"]


def test_ac_display_name_override_names_the_room(
    client: TestClient, ac_units: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    monkeypatch.setattr(registry, "load_display_names", lambda: {"test-unit-bed": "Guest Room"})

    resp = client.post("/api/actions/ac", json={"target": "guest room", "power": "on"})

    assert resp.status_code == 200
    assert [w["unit_id"] for w in ac_units] == ["test-unit-bed"]


def test_ac_unknown_room_lists_the_valid_ones_and_moves_nothing(
    client: TestClient, ac_units: List[Dict[str, Any]]
) -> None:
    resp = client.post("/api/actions/ac", json={"target": "garage", "power": "on"})

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    for valid in ("all", "Test Office", "Test Bedroom"):
        assert valid in detail
    assert ac_units == []


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"temperature": 40}, "16 to 31"),
        ({"temperature": 12}, "16 to 31"),
        ({"mode": "Dry"}, "Heat, Cool"),
        ({"mode": "Heat", "temperature": 5}, "10 to 31"),
    ],
)
def test_ac_unsupported_settings_are_refused_with_the_valid_choices(
    client: TestClient, ac_units: List[Dict[str, Any]], extra: Dict[str, Any], expected: str
) -> None:
    resp = client.post("/api/actions/ac", json={"target": "Test Office", **extra})

    assert resp.status_code == 422
    assert expected in resp.json()["detail"]
    assert ac_units == []


def test_ac_one_unit_that_cannot_take_the_setting_stops_the_whole_group(
    client: TestClient, ac_units: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    async def fetch() -> List[DeviceInfo]:
        return [_AC_UNITS[0], _ac_unit("test-unit-bed", "Test Bedroom", operation_modes=["Cool"])]

    monkeypatch.setattr(registry, "fetch_devices", fetch)

    resp = client.post("/api/actions/ac", json={"target": "all", "mode": "Heat"})

    assert resp.status_code == 422
    assert "Test Bedroom" in resp.json()["detail"]
    assert ac_units == []


@pytest.mark.parametrize(
    "body",
    [
        {"power": "on"},
        {"target": "  ", "power": "on"},
        {"target": "Test Office"},
        {"target": "Test Office", "power": "maybe"},
        {"target": "Test Office", "power": True},
        {"target": "Test Office", "temperature": "warm"},
        {"target": "Test Office", "temperature": True},
        {"target": "Test Office", "power": "on", "fan": "high"},
    ],
)
def test_ac_malformed_arguments_are_refused_and_move_nothing(
    client: TestClient, ac_units: List[Dict[str, Any]], body: Dict[str, Any]
) -> None:
    resp = client.post("/api/actions/ac", json=body)

    assert resp.status_code == 422
    assert ac_units == []


def test_ac_reports_an_offline_unit_without_failing_the_rest(
    client: TestClient, ac_units: List[Dict[str, Any]]
) -> None:
    _OFFLINE_AC.add("test-unit-bed")

    resp = client.post("/api/actions/ac", json={"target": "all", "power": "on"})

    assert resp.status_code == 200
    body = resp.json()
    assert (body["changed"], body["failed"], body["units"]) == (1, 1, ["Test Office"])


def test_ac_is_an_error_when_every_unit_fails(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    _OFFLINE_AC.update({"test-unit-office", "test-unit-bed"})

    resp = client.post("/api/actions/ac", json={"target": "all", "power": "on"})

    assert resp.status_code == 502


def test_manifest_declares_the_ac_parameters(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    cap = caps["ac"]
    assert (cap["kind"], cap["method"], cap["path"]) == ("write", "POST", "/api/actions/ac")
    assert cap["args"]["required"] == ["target"]
    assert cap["args"]["additionalProperties"] is False
    props = cap["args"]["properties"]
    assert set(props) == {"target", "power", "mode", "temperature"}
    assert props["power"]["enum"] == ["on", "off"]
    assert "turns an off unit on" in props["power"]["description"]
    assert props["temperature"]["type"] == "number"
    for valid in ("all", "Test Office", "Test Bedroom"):
        assert valid in props["target"]["description"]
    assert "Cool, Heat" in props["mode"]["description"]
    assert "Cool 16 to 31" in props["temperature"]["description"]
    # The one-unit actions keep working beside it.
    assert {"ac_on", "ac_off"} <= set(caps)


def test_manifest_still_publishes_when_the_units_cannot_be_read(
    client: TestClient, ac_units: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    async def broken() -> List[DeviceInfo]:
        raise OSError("MELCloud unreachable")

    monkeypatch.setattr(registry, "fetch_devices", broken)

    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    assert caps["ac"]["args"]["required"] == ["target"]
    assert "Valid targets" not in caps["ac"]["args"]["properties"]["target"]["description"]


def _patch_blinds(monkeypatch: pytest.MonkeyPatch, ok_by_id: Dict[str, bool]) -> List[Any]:
    """Fake ``move_blinds`` (records its calls) and the retry settle; returns the calls."""
    import app.webapp.actions_registry as registry

    calls: List[Any] = []

    async def fake_move_blinds(action: str, device_ids: Any = None) -> List[BlindOutcome]:
        calls.append((action, list(device_ids)))
        return [
            BlindOutcome(d, ok_by_id.get(d, True), None if ok_by_id.get(d, True) else "offline")
            for d in device_ids
        ]

    async def fake_settle(action: str, outcomes: List[BlindOutcome]) -> None:
        calls.append(("settle", action, [o.device_id for o in outcomes]))

    monkeypatch.setattr(registry, "move_blinds", fake_move_blinds)
    monkeypatch.setattr(registry, "settle_manual_move", fake_settle)
    return calls


_BLIND_NAMES = {
    "test-kitchen-blind-a": "Test Kitchen Left",
    "test-kitchen-blind-b": "Test Kitchen Right",
    "test-hall-blind": "Test Hall",
}


def _patch_blind_names(monkeypatch: pytest.MonkeyPatch, names: Dict[str, str]) -> None:
    import app.webapp.actions_registry as registry

    monkeypatch.setattr(registry, "blind_names", lambda: dict(names))


@pytest.fixture
def blinds(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """The three test blinds, all answering; the recorded ``move_blinds`` calls."""
    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    return _patch_blinds(monkeypatch, {})


def _opened(calls: List[Any]) -> List[str]:
    """The device ids the one recorded ``open`` move went to, in order."""
    moves = [c for c in calls if c[0] == "open"]
    assert len(moves) == 1
    return moves[0][1]


def test_blinds_all_opens_every_blind(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "all"})

    assert resp.status_code == 200
    assert resp.json() == {
        "action_id": "blinds", "ok": True, "action": "open", "target": "all", "moved": 3, "failed": 0,
    }
    assert _opened(blinds) == list(_BLIND_NAMES)
    assert ("settle", "open", list(_BLIND_NAMES)) in blinds


def test_blinds_kitchen_opens_only_the_configured_group(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "kitchen"})

    assert resp.status_code == 200
    assert (resp.json()["moved"], resp.json()["failed"]) == (2, 0)
    assert _opened(blinds) == list(_TEST_KITCHEN_BLINDS)


def test_blinds_one_named_blind_opens_exactly_that_one(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "  test HALL "})

    assert resp.status_code == 200
    assert resp.json()["moved"] == 1
    assert _opened(blinds) == ["test-hall-blind"]


@pytest.mark.parametrize("spoken, move", [("up", "open"), ("down", "close"), ("stop", "stop")])
def test_blinds_each_action_sends_its_move_to_the_named_blind(
    client: TestClient, blinds: List[Any], spoken: str, move: str
) -> None:
    resp = client.post("/api/actions/blinds", json={"action": spoken, "target": "Test Hall"})

    assert resp.status_code == 200
    assert resp.json() == {
        "action_id": "blinds", "ok": True, "action": move, "target": "Test Hall", "moved": 1, "failed": 0,
    }
    assert blinds == [(move, ["test-hall-blind"]), ("settle", move, ["test-hall-blind"])]


def test_blinds_down_all_and_stop_kitchen_resolve_the_targets_as_before(
    client: TestClient, blinds: List[Any]
) -> None:
    assert client.post("/api/actions/blinds", json={"action": "down", "target": "all"}).status_code == 200
    assert client.post("/api/actions/blinds", json={"action": " Stop ", "target": "kitchen"}).status_code == 200

    assert blinds[0] == ("close", list(_BLIND_NAMES))
    assert ("stop", list(_TEST_KITCHEN_BLINDS)) in blinds


@pytest.mark.parametrize("action", [None, "", "  ", "lower", "open", 3])
def test_blinds_without_a_valid_action_is_refused_with_the_valid_list_and_moves_nothing(
    client: TestClient, blinds: List[Any], action: Any
) -> None:
    body: Dict[str, Any] = {"target": "all"}
    if action is not None:
        body["action"] = action

    resp = client.post("/api/actions/blinds", json=body)

    assert resp.status_code == 422
    assert "valid actions: up, down, stop" in resp.json()["detail"]
    assert blinds == []


def test_blinds_unknown_name_lists_the_valid_targets_and_moves_nothing(
    client: TestClient, blinds: List[Any]
) -> None:
    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "garage"})

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "garage" in detail
    for valid in ("all", "kitchen", *_BLIND_NAMES.values()):
        assert valid in detail
    assert blinds == []


def test_blinds_a_name_shared_by_two_blinds_is_refused_not_guessed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_blind_names(monkeypatch, {"test-a": "Twin", "test-b": "twin"})
    calls = _patch_blinds(monkeypatch, {})

    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "Twin"})

    assert resp.status_code == 422
    assert "more than one blind" in resp.json()["detail"]
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"action": "up"},
        {"action": "up", "target": ""},
        {"action": "up", "target": 3},
        {"action": "up", "target": "all", "extra": 1},
    ],
)
def test_blinds_without_a_valid_target_argument_moves_nothing(
    client: TestClient, blinds: List[Any], body: Any
) -> None:
    resp = client.post("/api/actions/blinds", json=body) if body is not None else client.post("/api/actions/blinds")

    assert resp.status_code == 422
    assert blinds == []


def test_blinds_body_that_is_not_a_json_object_is_refused(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", content=b"[1]", headers={"content-type": "application/json"})

    assert resp.status_code == 422
    assert blinds == []


def test_blinds_reports_an_offline_blind_without_failing_the_rest(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    _patch_blinds(monkeypatch, {_TEST_KITCHEN_BLINDS[0]: False})

    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "kitchen"})

    assert resp.status_code == 200
    assert (resp.json()["moved"], resp.json()["failed"]) == (1, 1)


def test_blinds_is_an_error_when_every_blind_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    _patch_blinds(monkeypatch, {d: False for d in _BLIND_NAMES})

    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "all"})

    assert resp.status_code == 502
    assert "did not answer" in resp.json()["detail"]


def test_blinds_kitchen_without_config_names_the_missing_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    calls = _patch_blinds(monkeypatch, {})
    monkeypatch.setattr(registry, "_quick_actions_config", QuickActionsConfig())

    resp = client.post("/api/actions/blinds", json={"action": "up", "target": "kitchen"})

    assert resp.status_code == 503
    assert "kitchen_blind_device_ids" in resp.json()["detail"]
    assert calls == []


def test_manifest_declares_the_blinds_target_parameter(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_blind_names(monkeypatch, _BLIND_NAMES)

    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    cap = caps["blinds"]
    assert (cap["kind"], cap["method"], cap["path"]) == ("write", "POST", "/api/actions/blinds")
    assert "kitchen_blinds_up" not in caps
    assert cap["args"]["required"] == ["action", "target"]
    assert cap["args"]["additionalProperties"] is False
    assert cap["args"]["properties"]["action"]["enum"] == ["up", "down", "stop"]
    target = cap["args"]["properties"]["target"]
    assert target["type"] == "string"
    for valid in ("all", "kitchen", *_BLIND_NAMES.values()):
        assert valid in target["description"]
    # Every other action still takes no arguments.
    assert caps["plug_on"]["args"]["properties"] == {}


def test_manifest_still_publishes_when_the_blind_names_cannot_be_read(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    def broken() -> Dict[str, str]:
        raise OSError("devices.json unreadable")

    monkeypatch.setattr(registry, "blind_names", broken)

    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    assert caps["blinds"]["args"]["required"] == ["action", "target"]


def test_action_events_are_tagged_distinctly_from_webapp_ui_calls(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinguishability requirement: a call through this endpoint records a
    ``domain="action"`` telemetry event carrying the caller's actor — a plain
    webapp-UI plug toggle (``POST /api/tuya/{id}/switch``) never writes this
    domain at all.
    """
    import app.webapp.actions_registry as registry
    import app.webapp.routers.system.actions as router

    monkeypatch.setattr(registry, "set_switch", lambda device_id, on: {})

    recorded: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        router.telemetry,
        "record_event",
        lambda domain, event_type, **kwargs: recorded.append(
            {"domain": domain, "event_type": event_type, **kwargs}
        ),
    )

    resp = client.post("/api/actions/plug_on", headers={"X-Automation-Source": "StreamDeck"})

    assert resp.status_code == 200
    assert len(recorded) == 1
    assert recorded[0]["domain"] == "action"
    assert recorded[0]["event_type"] == "plug_on"
    assert recorded[0]["source"] == "streamdeck"
    assert recorded[0]["outcome"] == "ok"


# ---- GET /api/capabilities: the voice connector's manifest of these actions.
# Only the manifest is read: no action runs, so no device is touched.

_ID = re.compile(r"^[a-z0-9_.-]{1,64}$")
_METHOD_OF_KIND = {"read": "GET", "write": "POST"}


def test_every_action_has_a_voice_description() -> None:
    missing = sorted(a for a in ACTIONS if not DESCRIPTIONS.get(a, "").strip())
    assert missing == [], f"actions with no voice description: {missing}"


def test_manifest_lists_every_action_under_the_contract(client: TestClient) -> None:
    resp = client.get("/api/capabilities")

    assert resp.status_code == 200
    body = resp.json()
    assert body["contract"] == 1
    assert body["domain"] == "home"
    caps = body["capabilities"]
    assert [c["id"] for c in caps] == list(ACTIONS)
    for cap in caps:
        assert _ID.match(cap["id"]), cap["id"]
        assert 0 < len(cap["description"]) <= 200 and "\n" not in cap["description"]
        assert _METHOD_OF_KIND[cap["kind"]] == cap["method"]
        assert cap["path"] == f"/api/actions/{cap['id']}"
        assert cap["args"]["type"] == "object"


# ---- alarm_status: a read-only action served by GET, never the panel's write path.


def _status_state() -> SecurityState:
    from src.security.risco_client import SecurityZone

    return SecurityState(
        reachable=True,
        label="Armed",
        mode="armed",
        zones=[
            SecurityZone(id=1, name="Zone 1", triggered=True),
            SecurityZone(id=2, name="Zone 2", triggered=True),
            SecurityZone(id=3, name="Garage", triggered=False),
        ],
    )


@pytest.fixture
def alarm_status_env(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """A faked panel read plus a tripwire on every write path; returns the write calls."""
    import app.webapp.actions_registry as registry
    import app.webapp.alarm_notify as alarm_notify
    from app.webapp import read_snapshot

    writes: List[str] = []

    async def fake_fetch() -> SecurityState:
        return _status_state()

    async def fake_control_system(action: str, *args: Any, **kwargs: Any) -> SecurityState:
        writes.append(action)
        raise AssertionError("alarm_status must not send a command to the panel")

    monkeypatch.setattr("app.webapp.routers.security.security.fetch_security_state", fake_fetch)
    monkeypatch.setattr(registry, "fetch_security_state", fake_fetch)
    monkeypatch.setattr(registry, "load_security_display_names", lambda: {"2": "Kitchen window"})
    monkeypatch.setattr(alarm_notify, "control_system", fake_control_system)
    monkeypatch.setattr(alarm_notify, "perform_manual_alarm_action", fake_control_system)
    read_snapshot.invalidate("security")
    return writes


def test_alarm_status_reports_mode_label_and_triggered_zones(
    client: TestClient, alarm_status_env: List[str]
) -> None:
    resp = client.get("/api/actions/alarm_status", headers={"X-Automation-Source": "voice"})

    assert resp.status_code == 200
    assert resp.json() == {
        "action_id": "alarm_status",
        "ok": True,
        "mode": "armed",
        "label": "Armed",
        "reachable": True,
        "triggered_zones": ["Zone 1", "Kitchen window"],
    }
    assert alarm_status_env == []


def test_alarm_status_matches_api_security(client: TestClient, alarm_status_env: List[str]) -> None:
    status = client.get("/api/actions/alarm_status").json()
    security = client.get("/api/security").json()

    assert (status["mode"], status["label"]) == (security["mode"], security["label"])


def test_alarm_status_refuses_an_unknown_argument(client: TestClient, alarm_status_env: List[str]) -> None:
    resp = client.get("/api/actions/alarm_status?zone=2&mode=disarm")

    assert resp.status_code == 422
    assert "mode" in resp.json()["detail"] and "zone" in resp.json()["detail"]
    assert alarm_status_env == []


def test_alarm_status_ignores_the_auth_token_in_the_query(
    client: TestClient, alarm_status_env: List[str]
) -> None:
    assert client.get("/api/actions/alarm_status?token=abc").status_code == 200


def test_alarm_status_refuses_post_and_a_write_refuses_get(
    client: TestClient, alarm_status_env: List[str]
) -> None:
    posted = client.post("/api/actions/alarm_status")
    got = client.get("/api/actions/alarm_disarm")

    assert (posted.status_code, posted.headers["allow"]) == (405, "GET")
    assert (got.status_code, got.headers["allow"]) == (405, "POST")
    assert alarm_status_env == []  # the GET did not run the disarm


def test_manifest_publishes_alarm_status_as_a_read(client: TestClient) -> None:
    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    cap = caps["alarm_status"]
    assert (cap["kind"], cap["method"], cap["path"]) == ("read", "GET", "/api/actions/alarm_status")
    assert cap["description"].strip()
    assert cap["args"] == {"type": "object", "properties": {}, "additionalProperties": False}
    assert caps["alarm_disarm"]["kind"] == "write"


# ---- ac_status: a read-only action served by GET, never a write to a unit.


def test_ac_status_reports_each_unit_and_sends_no_command(
    client: TestClient, ac_units: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry
    from app.webapp import read_snapshot

    units = [
        _ac_unit("test-unit-office", "Test Office", power=True, operation_mode="Heat",
                 set_temperature=21.5, room_temperature=19.0),
        _ac_unit("test-unit-bed", "Test Bedroom", power=False, reachable=False,
                 room_temperature=None),
    ]

    async def fetch() -> List[DeviceInfo]:
        return units

    monkeypatch.setattr(registry, "fetch_devices", fetch)
    monkeypatch.setattr(registry, "load_display_names", lambda: {"test-unit-bed": "Guest Room"})
    read_snapshot.invalidate("units")

    resp = client.get("/api/actions/ac_status", headers={"X-Automation-Source": "voice"})

    assert resp.status_code == 200
    assert resp.json() == {
        "action_id": "ac_status",
        "ok": True,
        "units": [
            {"name": "Test Office", "power": "on", "mode": "Heat", "target_temperature": 21.5,
             "room_temperature": 19.0, "reachable": True},
            {"name": "Guest Room", "power": "off", "mode": "Cool", "target_temperature": 24.0,
             "room_temperature": None, "reachable": False},
        ],
    }
    assert ac_units == []  # no set_device_state call


def test_ac_status_reports_an_unknown_power_as_none(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry
    from app.webapp import read_snapshot

    async def fetch() -> List[DeviceInfo]:
        return [_ac_unit("test-unit-office", "Test Office", power=None)]

    monkeypatch.setattr(registry, "fetch_devices", fetch)
    read_snapshot.invalidate("units")

    assert client.get("/api/actions/ac_status").json()["units"][0]["power"] is None


def test_ac_status_refuses_an_argument(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.get("/api/actions/ac_status?target=all&power=off")

    assert resp.status_code == 422
    assert "power" in resp.json()["detail"] and "target" in resp.json()["detail"]
    assert ac_units == []


def test_ac_status_ignores_the_auth_token_in_the_query(client: TestClient) -> None:
    assert client.get("/api/actions/ac_status?token=abc").status_code == 200


def test_ac_status_refuses_post(client: TestClient, ac_units: List[Dict[str, Any]]) -> None:
    resp = client.post("/api/actions/ac_status", json={"target": "all", "power": "off"})

    assert (resp.status_code, resp.headers["allow"]) == (405, "GET")
    assert ac_units == []


def test_manifest_publishes_ac_status_as_a_read(client: TestClient) -> None:
    caps = {c["id"]: c for c in client.get("/api/capabilities").json()["capabilities"]}

    cap = caps["ac_status"]
    assert (cap["kind"], cap["method"], cap["path"]) == ("read", "GET", "/api/actions/ac_status")
    assert cap["description"].strip()
    assert cap["args"] == {"type": "object", "properties": {}, "additionalProperties": False}
    assert caps["ac"]["kind"] == "write"

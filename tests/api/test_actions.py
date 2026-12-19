"""``POST /api/actions/{action_id}`` — the generalized action alias (issue #641)."""

from __future__ import annotations

import re
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.webapp.actions_registry import ACTIONS, DESCRIPTIONS
from src.devices.blind_automation import BlindOutcome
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
    resp = client.post("/api/actions/blinds", json={"target": "all"})

    assert resp.status_code == 200
    assert resp.json() == {
        "action_id": "blinds", "ok": True, "action": "open", "target": "all", "moved": 3, "failed": 0,
    }
    assert _opened(blinds) == list(_BLIND_NAMES)
    assert ("settle", "open", list(_BLIND_NAMES)) in blinds


def test_blinds_kitchen_opens_only_the_configured_group(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", json={"target": "kitchen"})

    assert resp.status_code == 200
    assert (resp.json()["moved"], resp.json()["failed"]) == (2, 0)
    assert _opened(blinds) == list(_TEST_KITCHEN_BLINDS)


def test_blinds_one_named_blind_opens_exactly_that_one(client: TestClient, blinds: List[Any]) -> None:
    resp = client.post("/api/actions/blinds", json={"target": "  test HALL "})

    assert resp.status_code == 200
    assert resp.json()["moved"] == 1
    assert _opened(blinds) == ["test-hall-blind"]


def test_blinds_unknown_name_lists_the_valid_targets_and_moves_nothing(
    client: TestClient, blinds: List[Any]
) -> None:
    resp = client.post("/api/actions/blinds", json={"target": "garage"})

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

    resp = client.post("/api/actions/blinds", json={"target": "Twin"})

    assert resp.status_code == 422
    assert "more than one blind" in resp.json()["detail"]
    assert calls == []


@pytest.mark.parametrize("body", [None, {}, {"target": ""}, {"target": 3}, {"target": "all", "extra": 1}])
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

    resp = client.post("/api/actions/blinds", json={"target": "kitchen"})

    assert resp.status_code == 200
    assert (resp.json()["moved"], resp.json()["failed"]) == (1, 1)


def test_blinds_is_an_error_when_every_blind_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    _patch_blinds(monkeypatch, {d: False for d in _BLIND_NAMES})

    resp = client.post("/api/actions/blinds", json={"target": "all"})

    assert resp.status_code == 502
    assert "did not answer" in resp.json()["detail"]


def test_blinds_kitchen_without_config_names_the_missing_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.webapp.actions_registry as registry

    _patch_blind_names(monkeypatch, _BLIND_NAMES)
    calls = _patch_blinds(monkeypatch, {})
    monkeypatch.setattr(registry, "_quick_actions_config", QuickActionsConfig())

    resp = client.post("/api/actions/blinds", json={"target": "kitchen"})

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
    assert cap["args"]["required"] == ["target"]
    assert cap["args"]["additionalProperties"] is False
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

    assert caps["blinds"]["args"]["required"] == ["target"]


def test_action_events_are_tagged_distinctly_from_webapp_ui_calls(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinguishability requirement: a call through this endpoint records a
    ``domain="action"`` telemetry event carrying the caller's actor — a plain
    webapp-UI plug toggle (``POST /api/tuya/{id}/switch``) never writes this
    domain at all.
    """
    import app.webapp.actions_registry as registry
    import app.webapp.routers.actions as router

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

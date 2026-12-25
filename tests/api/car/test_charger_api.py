"""``/api/charger``: unknown when unreachable, no hardware ids, and controls behind the app's sign-in."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.unit.devices import _fake_charger
from tests.unit.devices._fake_charger import FakeCharger

_CONTROL = "/api/charger/control"


@pytest.fixture
def charger(monkeypatch: pytest.MonkeyPatch, device_writes_allowed: None) -> FakeCharger:
    return _fake_charger.install(monkeypatch)


def test_no_charger_set_up(client: TestClient) -> None:
    body = client.get("/api/charger").json()
    assert body["configured"] is False and body["reading"] is None
    assert client.post(_CONTROL, json={"paused": True}).status_code in (502, 503)


def test_a_reading_without_address_or_ids(client: TestClient, charger: FakeCharger) -> None:
    charger.data.update(ID="unit-id-value", IP=_fake_charger.HOST, SSID="wifi-name-value")
    answer = client.get("/api/charger")
    reading = answer.json()["reading"]
    assert (reading["state"], reading["set_current_a"], reading["grid_w"]) == ("disconnected", 6, -1200.5)
    for secret in (_fake_charger.HOST, _fake_charger.MAC, "unit-id-value", "wifi-name-value"):
        assert secret not in answer.text


@pytest.mark.parametrize(("code", "charging", "plugged_in", "fault"), [
    (0, False, False, False), (1, False, True, False), (2, True, True, False),
    (4, False, None, True), (9, None, None, False),
])
def test_the_page_gets_derived_flags(
    client: TestClient, charger: FakeCharger, code: int, charging: object, plugged_in: object, fault: bool,
) -> None:
    charger.data["ChargeState"] = code
    reading = client.get("/api/charger").json()["reading"]
    assert (reading["charging"], reading["plugged_in"], reading["fault"]) == (charging, plugged_in, fault)


def test_an_unreachable_charger_is_unknown_not_idle(client: TestClient, charger: FakeCharger) -> None:
    charger.host = None
    body = client.get("/api/charger").json()
    assert body["configured"] is True and body["reading"] is None


@pytest.mark.parametrize(("sent", "field", "write"), [
    ({"paused": True}, "paused", "Paused=1"),
    ({"dynamic": False}, "dynamic", "Dynamic=0"),
    ({"current_a": 10}, "set_current_a", "Intensity=10"),
])
def test_a_control_answers_with_what_the_charger_confirmed(
    client: TestClient, charger: FakeCharger, sent: dict, field: str, write: str,
) -> None:
    body = client.post(_CONTROL, json=sent).json()
    assert body["reading"][field] == next(iter(sent.values()))
    assert charger.writes == [write]
    assert client.get("/api/charger").json()["reading"] == body["reading"]


def test_a_control_the_charger_did_not_confirm_is_an_error(client: TestClient, charger: FakeCharger) -> None:
    charger.ignore_writes = True
    answer = client.post(_CONTROL, json={"paused": True})
    assert answer.status_code == 502 and "did not confirm" in answer.json()["detail"]


def test_a_current_out_of_range_is_refused(client: TestClient, charger: FakeCharger) -> None:
    assert client.post(_CONTROL, json={"current_a": 40}).status_code == 400
    assert charger.writes == []


@pytest.mark.parametrize("body", [
    {}, {"paused": True, "dynamic": True}, {"paused": 1}, {"current_a": "10"}, {"Locked": True},
])
def test_a_malformed_control_is_refused(client: TestClient, charger: FakeCharger, body: dict) -> None:
    assert client.post(_CONTROL, json=body).status_code == 422
    assert charger.writes == []


def test_another_device_must_sign_in(charger: FakeCharger, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.webapp.server import app

    monkeypatch.setattr(app.state.webapp_config, "auth_token", "test-bearer-xyz")
    remote = TestClient(app, client=("192.0.2.1", 12345))
    assert remote.get("/api/charger").status_code == 401
    assert remote.post(_CONTROL, json={"paused": True}).status_code == 401
    assert charger.writes == []
    signed_in = {"Authorization": "Bearer test-bearer-xyz"}
    assert remote.post(_CONTROL, json={"paused": True}, headers=signed_in).status_code == 200

"""API smoke for the blind travel times, calibration and presets.

``set_cover`` and the device list are fakes: no real blind is touched.
"""

from __future__ import annotations

from typing import List, Tuple

import pytest
from fastapi.testclient import TestClient

from src.devices.tuya import blind_automation as B
from src.devices.tuya import blind_targets
from src.devices.tuya.tuya_client import TuyaDeviceInfo


@pytest.fixture
def lan(monkeypatch: pytest.MonkeyPatch) -> List[Tuple[str, str]]:
    sent: List[Tuple[str, str]] = []
    info = TuyaDeviceInfo(
        device_id="blind-1", name="Test Blind", ip="192.0.2.1", version=3.4,
        has_local_key=True, category="qt", cover_control_dps="1",
    )
    for module in (B, blind_targets):
        monkeypatch.setattr(module, "list_devices", lambda: [info])
    monkeypatch.setattr(blind_targets, "load_tuya_display_names", lambda: {})
    monkeypatch.setattr(B, "set_cover", lambda d, a: sent.append((d, a)))
    return sent


def test_timing_is_listed_and_edited(client: TestClient, lan) -> None:
    (card,) = client.get("/api/blinds/timing").json()["blinds"]
    assert card["name"] == "Test Blind"
    assert (card["down_s"], card["up_s"], card["position"]) == (None, None, None)

    body = client.put("/api/blinds/timing/blind-1", json={"down_s": 21, "up_s": 23}).json()
    assert (body["blinds"][0]["down_s"], body["blinds"][0]["up_s"]) == (21.0, 23.0)
    body = client.put("/api/blinds/timing/blind-1", json={"group": "kitchen"}).json()
    assert body["blinds"][0]["down_s"] == 21.0

    assert client.put("/api/blinds/timing/blind-1", json={"down_s": 0}).status_code == 400
    assert client.put("/api/blinds/timing/nope", json={"down_s": 9}).status_code == 404
    assert lan == []


def test_preset_refuses_an_untimed_blind_and_an_odd_fraction(client: TestClient, lan) -> None:
    assert client.post("/api/tuya/blind-1/preset", json={"preset": 0.5}).status_code == 409
    assert client.post("/api/tuya/blind-1/preset", json={"preset": 0.6}).status_code == 400
    assert client.post("/api/tuya/nope/preset", json={"preset": 0.5}).status_code == 404
    assert lan == []


def test_calibration_steps_answer_each_condition(client: TestClient, lan) -> None:
    url = "/api/blinds/timing/blind-1/calibrate"
    done = client.post(url, json={"direction": "down", "step": "done"})
    assert done.status_code == 409

    started = client.post(url, json={"direction": "down", "step": "start"}).json()
    assert started["blinds"][0]["calibrating"] == "down"
    # Done at once is no travel time.
    assert client.post(url, json={"direction": "down", "step": "done"}).status_code == 400
    client.post(url, json={"direction": "down", "step": "cancel"})
    assert lan == [("blind-1", "close"), ("blind-1", "stop")]

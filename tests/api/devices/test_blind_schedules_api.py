"""API smoke for ``GET``/``PUT /api/blinds/schedules`` (issue #871)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import src.devices.tuya.blind_automation as B

    path = tmp_path / "blind_schedules.json"
    monkeypatch.setattr(B, "SCHEDULES_PATH", path)
    return path


def test_blind_schedules_round_trip(client: TestClient, store) -> None:
    assert client.get("/api/blinds/schedules").json() == {"enabled": False, "count": 0, "entries": []}
    put = client.put(
        "/api/blinds/schedules",
        json={"entries": [
            {"id": "weekend-up", "time": "07:00", "days": ["sat", "sun"], "action": "open"},
            {"id": "down", "time": "21:30", "action": "close", "presence": "away",
             "targets": ["blind-1"], "enabled": False},
        ]},
    )
    assert put.status_code == 200
    body = client.get("/api/blinds/schedules").json()
    assert body["count"] == 1  # only enabled entries count
    by_id = {e["id"]: e for e in body["entries"]}
    assert by_id["weekend-up"]["days"] == ["sat", "sun"]
    assert by_id["weekend-up"]["presence"] == "any"
    assert by_id["down"]["targets"] == ["blind-1"]
    # The next run is worked out on read: home wall time, none when off.
    assert by_id["weekend-up"]["next_fire"][10:16] == "T07:00"
    assert by_id["down"]["next_fire"] is None
    assert "next_fire" not in store.read_text(encoding="utf-8")


def test_blind_schedule_one_off_round_trips_and_next_fire_is_ignored(
    client: TestClient, store
) -> None:
    body = client.put("/api/blinds/schedules", json={"entries": [
        {"id": "once", "time": "07:00", "date": "2099-01-02", "next_fire": "2000-01-01T00:00:00"},
        {"id": "past", "time": "07:00", "date": "2020-01-02"},
    ]}).json()
    once, past = body["entries"]
    assert once["date"] == "2099-01-02"
    assert once["next_fire"].startswith("2099-01-02T07:00")
    assert past["next_fire"] is None


def test_blind_schedules_reject_a_non_list(client: TestClient, store) -> None:
    response = client.put("/api/blinds/schedules", json={"entries": {"id": "x"}})
    assert response.status_code == 400


def test_alarm_pairing_switch_round_trips(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import src.devices.tuya.blind_automation as B

    monkeypatch.setattr(B, "ALARM_PREFS_PATH", tmp_path / "blind_alarm.json")
    assert client.get("/api/blinds/alarm-pairing").json() == {"follow_alarm": False}
    put = client.put("/api/blinds/alarm-pairing", json={"follow_alarm": True})
    assert put.status_code == 200 and put.json() == {"follow_alarm": True}
    assert client.get("/api/blinds/alarm-pairing").json() == {"follow_alarm": True}
    assert client.put("/api/blinds/alarm-pairing", json={}).status_code == 422

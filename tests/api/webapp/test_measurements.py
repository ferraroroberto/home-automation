"""``GET /api/measurements/freshness``: ok, stopped and unknown stay apart."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import telemetry
from src.energy.meters import energy_history
from src.energy.meters import measurement_archive as archive
from src.energy.solar.huawei_client import EnergyState
from src.telemetry import Reading

_URL = "/api/measurements/freshness"


@pytest.fixture()
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(telemetry, "DEFAULT_DB_PATH", tmp_path / "telemetry.sqlite3")
    monkeypatch.setattr(energy_history, "DEFAULT_DB_PATH", tmp_path / "energy.sqlite3")
    telemetry.init_db(tmp_path / "telemetry.sqlite3")
    energy_history.init_db(tmp_path / "energy.sqlite3")
    return tmp_path


def _fill(now: int, circuit_age: int = 60) -> None:
    settled = now - archive.SETTLE_S
    newest_settled_day = settled - settled % archive.DAY_S - 3600
    for ts in (newest_settled_day, now - 60):
        telemetry.record_readings([Reading("hvac", "u1", "room_temperature", value_num=18.0)], ts=ts)
        energy_history.record_sample(EnergyState(pv_power_w=1.0), ts=ts)
    telemetry.record_readings([Reading("circuit", "m1:1", "power_w", value_num=1.0)], ts=now - circuit_age)
    telemetry.compact_and_prune()
    energy_history.compact_and_prune()


def test_fresh_stores_read_ok_with_the_last_saved_day(client: TestClient, stores: Path) -> None:
    _fill(int(time.time()))
    body = client.get(_URL).json()
    assert body["state"] == "ok", body
    assert [s["id"] for s in body["sources"]] == ["hvac", "circuit", "energy"]
    assert all(s["last_saved_day"] and s["newest_ts"] for s in body["sources"])


def test_one_stopped_source_is_named_and_leads(client: TestClient, stores: Path) -> None:
    _fill(int(time.time()), circuit_age=5 * 3600)
    body = client.get(_URL).json()
    assert body["state"] == "stale"
    assert {s["id"]: s["state"] for s in body["sources"]} == {
        "hvac": "ok", "circuit": "stale", "energy": "ok",
    }


def test_an_unreadable_store_is_unknown_never_ok(
    client: TestClient, stores: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fill(int(time.time()))
    (stores / "broken.sqlite3").write_bytes(b"this is not a database" * 100)
    monkeypatch.setattr(telemetry, "DEFAULT_DB_PATH", stores / "broken.sqlite3")
    response = client.get(_URL)
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "unknown"
    assert body["sources"][0]["newest_ts"] is None and body["sources"][2]["state"] == "ok"

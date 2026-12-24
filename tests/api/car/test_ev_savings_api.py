"""API smoke for the EV savings routes: local stores only, inputs saved to a temp file."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.devices.car import ev_savings_settings, tesla_client, tesla_history
from src.energy.meters import energy_history


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
    monkeypatch.setattr(energy_history, "DEFAULT_DB_PATH", tmp_path / "energy.sqlite3")
    monkeypatch.setattr(ev_savings_settings, "DEFAULT_PATH", tmp_path / "ev_savings.json")
    monkeypatch.setattr("src.devices.car.tesla_auth.is_configured", lambda _cfg: True)

    async def _no_cloud(**_kw):
        raise AssertionError("a savings route called the Fleet API")

    monkeypatch.setattr(tesla_client, "read_vehicle", _no_cloud)
    return tmp_path


def test_savings_start_unknown_and_follow_the_inputs(client: TestClient, stores: Path) -> None:
    body = client.get("/api/tesla/savings").json()
    assert body["configured"] and body["saved_eur"] is None and "purchase_date" in body["missing"]

    saved = client.put("/api/settings/ev-savings", json={"purchase_date": "2020-01-01", "ev_price_eur": 20000})
    assert saved.status_code == 200 and saved.json()["inputs"]["ev_price_eur"] == 20000
    assert client.get("/api/settings/ev-savings").json()["inputs"]["purchase_date"] == "2020-01-01"
    assert client.get("/api/tesla/savings").json()["since"] == "2020-01-01"


def test_a_refused_input_is_a_400_and_saves_nothing(client: TestClient, stores: Path) -> None:
    assert client.put("/api/settings/ev-savings", json={"ev_price_eur": "cheap"}).status_code == 400
    assert not (stores / "ev_savings.json").exists()


def test_an_unconfigured_car_opens_no_store(client: TestClient, stores: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.devices.car.tesla_auth.is_configured", lambda _cfg: False)
    assert client.get("/api/tesla/savings").json() == {"configured": False}
    assert client.get("/api/settings/ev-savings").json()["measured_kwh_per_100km"] is None
    assert not (stores / "tesla.sqlite3").exists()

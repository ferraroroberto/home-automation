"""API smoke for the solar savings routes: local stores only, inputs saved to a temp file."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.energy.meters import energy_history
from src.energy.solar import pv_system_config, savings_settings


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(energy_history, "DEFAULT_DB_PATH", tmp_path / "energy.sqlite3")
    monkeypatch.setattr(pv_system_config, "DEFAULT_CONFIG_PATH", tmp_path / "pv_system.json")
    monkeypatch.setattr(savings_settings, "DEFAULT_PATH", tmp_path / "solar_savings.json")
    energy_history.init_db()
    return tmp_path


def test_savings_need_a_start_date_and_follow_the_inputs(client: TestClient, stores: Path) -> None:
    body = client.get("/api/energy/solar-savings").json()
    assert body["since"] is None and "installed_on" in body["missing"] and body["up_front_eur"] is None

    (stores / "pv_system.json").write_text(json.dumps(
        {"arrays": [{"kwp": 4.0}], "installed_on": "2024-01-01", "panels": 10}), encoding="utf-8")
    saved = client.put("/api/settings/solar-savings",
                       json={"solar_cost_eur": 8000, "heat_pump_cost_eur": 4000, "income_tax_status": "not_claimed"})
    assert saved.status_code == 200 and saved.json()["inputs"]["solar_cost_eur"] == 8000
    body = client.get("/api/energy/solar-savings?expected=true").json()
    assert body["since"] == "2024-01-01" and body["panels"] == 10 and body["up_front_eur"] == 12000
    assert body["expected"] is True and body["saved_eur"] is None  # no readings yet


def test_a_refused_input_is_a_400_and_saves_nothing(client: TestClient, stores: Path) -> None:
    assert client.put("/api/settings/solar-savings", json={"income_tax_status": "maybe"}).status_code == 400
    assert not (stores / "solar_savings.json").exists()

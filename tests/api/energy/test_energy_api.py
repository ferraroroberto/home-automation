"""API smoke for the energy-flow endpoint.

``GET /api/energy`` flattens an ``EnergyState`` — fetcher faked, never the
live FusionSolar/Modbus backend.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.energy.meters import energy_history
from src.energy.solar.huawei_client import EnergyState
from src.energy.solar.pv_forecast import PvForecast


def test_energy_route_runs_with_monkeypatched_cloud(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /api/energy`` flattens an ``EnergyState`` — fetcher faked, no cloud."""
    state = EnergyState(
        grid_import_w=0.0,
        grid_export_w=1200.0,
        pv_power_w=2500.0,
        house_consumption_w=1300.0,
        pv_surplus_w=1200.0,
        meter_reachable=True,
        inverter_reachable=True,
    )

    async def fake_fetch_energy_state() -> EnergyState:
        return state

    monkeypatch.setattr(
        "app.webapp.routers.energy.energy.fetch_energy_state", fake_fetch_energy_state
    )

    resp = client.get("/api/energy")
    assert resp.status_code == 200
    body = resp.json()
    assert body["pv_power_w"] == 2500.0
    assert body["inverter_reachable"] is True
    assert body["meter_reachable"] is True


@pytest.fixture
def blank_history_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An energy-history path nothing has initialised: no file, so no tables."""
    db = tmp_path / "blank" / "energy_history.sqlite3"
    monkeypatch.setattr(energy_history, "DEFAULT_DB_PATH", db)
    return db


def test_forecast_answers_without_actuals_on_a_blank_history(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, blank_history_db: Path
) -> None:
    """An instance that runs no sampler still serves the forecast curve."""
    expected = [{"hour": 12, "wh": 1500.0}]

    async def fake_fetch_pv_forecast(day: str) -> PvForecast:
        return PvForecast(available=True, day=day, expected=expected, expected_total_wh=1500.0)

    monkeypatch.setattr("app.webapp.routers.energy.energy.fetch_pv_forecast", fake_fetch_pv_forecast)

    resp = client.get("/api/energy/forecast")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["expected"] == expected
    assert body["actual"] and all(point["wh"] is None for point in body["actual"])
    assert body["actual_gap_hours"] == 0


@pytest.mark.parametrize(
    "url",
    [
        "/api/energy/history",
        "/api/energy/today",
        "/api/energy/aggregate?range=total",
        "/api/energy/cost",
    ],
)
def test_history_reads_answer_on_a_blank_history(
    client: TestClient, blank_history_db: Path, url: str
) -> None:
    assert client.get(url).status_code == 200

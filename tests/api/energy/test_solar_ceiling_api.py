"""API smoke for ``GET /api/energy/ceiling`` (the Seasonal ceiling card).

The config loaders and the history store are monkeypatched; coordinates are
invented. Always 200: an unconfigured array or location is a reason, not an
error.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from app.webapp.routers.energy import solar_ceiling as C
from src.energy.solar.pv_system_config import PvArray, PvSystemConfig
from src.local_time import HOME_TZ
from src.location_config import LocationConfig

_SYSTEM = PvSystemConfig(arrays=[PvArray(kwp=4.0, tilt_deg=30.0, azimuth_deg=0.0)])
_LOCATION = LocationConfig(lat=46.0, lon=9.0)


def _yesterday_bucket() -> List[Dict[str, Any]]:
    day = datetime.now(HOME_TZ).date() - timedelta(days=1)
    return [{"key": day.isoformat(), "pv_wh": 5000.0, "pv_seconds": 86400.0,
             "partial": False, "pv_missing": False}]


def test_unconfigured_array_is_a_reason(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(C, "load_pv_system_config", lambda: None)
    body = client.get("/api/energy/ceiling").json()
    assert body == {"available": False, "reason": "not_configured"}


def test_missing_location_is_a_reason(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(C, "load_pv_system_config", lambda: _SYSTEM)
    monkeypatch.setattr(C, "load_location_config", lambda: None)
    body = client.get("/api/energy/ceiling").json()
    assert body == {"available": False, "reason": "no_location"}


def test_configured_returns_the_card_payload(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(C, "load_pv_system_config", lambda: _SYSTEM)
    monkeypatch.setattr(C, "load_location_config", lambda: _LOCATION)
    monkeypatch.setattr(C, "aggregate", lambda period, count: _yesterday_bucket())
    response = client.get("/api/energy/ceiling")
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["today"]["date"] == datetime.now(HOME_TZ).date().isoformat()
    assert body["system"]["kwp"] == 4.0
    assert body["yesterday"]["measured_kwh"] == 5.0
    assert len(body["days"]) in (365, 366)
    assert date.fromisoformat(body["days"][0]["date"]).month == 1

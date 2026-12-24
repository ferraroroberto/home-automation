"""The phones' trip trail: OwnTracks points in over the tailnet, a drive's route out.

Every point here is synthetic. A declared phone signing in with its secret over
the tailnet is stored under its id; anything else is refused.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.devices.car import tesla_history, trail

_TAILNET_PEER = ("100.101.102.103", 40000)
_SECRET = "synthetic-phone-secret"


def _auth(device: str, secret: str = _SECRET) -> dict:
    token = base64.b64encode(f"{device}:{secret}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _location(ts: int, lat: float = 10.0, lon: float = 20.0, **extra) -> dict:
    return {"_type": "location", "lat": lat, "lon": lon, "tst": ts, "vel": 50, "acc": 12, "tid": "pa", **extra}


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "tesla_history.sqlite3"
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", db)
    config = tmp_path / "car_trail.json"
    config.write_text(json.dumps({"devices": {"phone-a": {"label": "Person A"}}}), encoding="utf-8")
    monkeypatch.setattr(trail, "DEFAULT_CONFIG_PATH", config)
    monkeypatch.setattr(trail, "load_dotenv", lambda **_kw: None)
    monkeypatch.setenv("CAR_TRAIL_SECRET_PHONE_A", _SECRET)
    return db


@pytest.fixture
def phone(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A tailnet peer, with the app's bearer token set (which the phone never sends)."""
    from app.webapp.server import app

    monkeypatch.setattr(app.state.webapp_config, "auth_token", "test-bearer-xyz")
    return TestClient(app, client=_TAILNET_PEER)


def _stored(db: Path) -> list[tuple]:
    with tesla_history.connect_store(db) as conn:
        return [tuple(r) for r in conn.execute("SELECT device, ts, speed_kmh, accuracy_m FROM trail_points")]


def test_a_declared_phone_over_the_tailnet_is_stored_with_its_device(phone: TestClient, store: Path) -> None:
    now = int(time.time())
    resp = phone.post("/api/trail/owntracks", headers=_auth("phone-a"), json=_location(now))
    assert resp.status_code == 200 and resp.json() == []
    # OwnTracks resends a point it could not confirm: it is stored once.
    phone.post("/api/trail/owntracks", headers=_auth("phone-a"), json=_location(now))
    assert _stored(store) == [("phone-a", now, 50.0, 12.0)]


def test_messages_that_are_not_a_location_are_accepted_and_dropped(phone: TestClient, store: Path) -> None:
    now = int(time.time())
    body = [{"_type": "transition", "tst": now}, _location(now, lat=91.0), _location(now - 40 * 86400),
            _location(now, vel=-1)]
    assert phone.post("/api/trail/owntracks", headers=_auth("phone-a"), json=body).status_code == 200
    assert _stored(store) == [("phone-a", now, None, 12.0)]


@pytest.mark.parametrize(("headers", "status"), [
    pytest.param({}, 401, id="no-sign-in"),
    pytest.param(_auth("phone-b"), 403, id="undeclared-device"),
    pytest.param(_auth("phone-a", "wrong"), 401, id="wrong-secret"),
    pytest.param(_auth("car"), 403, id="the-car-id"),
])
def test_a_phone_that_cannot_sign_in_is_refused(phone: TestClient, store: Path, headers, status) -> None:
    resp = phone.post("/api/trail/owntracks", headers=headers, json=_location(int(time.time())))
    assert resp.status_code == status
    assert not store.exists() or _stored(store) == []


def test_an_undeclared_device_is_logged(phone: TestClient, store: Path, caplog) -> None:
    phone.post("/api/trail/owntracks", headers=_auth("phone-b"), json=_location(int(time.time())))
    assert any("undeclared device" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("peer", "headers"), [
    pytest.param(("192.0.2.1", 40000), {}, id="public-address"),
    pytest.param(("10.0.0.7", 40000), {}, id="lan-address"),
    pytest.param(("127.0.0.1", 40000), {}, id="this-pc"),
    pytest.param(_TAILNET_PEER, {"X-Forwarded-For": "198.51.100.4"}, id="through-a-proxy"),
    pytest.param(("127.0.0.1", 40000), {"Tailscale-Funnel-Request": "?1"}, id="through-funnel"),
])
def test_nothing_outside_the_tailnet_reaches_the_ingest(store: Path, monkeypatch, peer, headers) -> None:
    from app.webapp.server import app

    monkeypatch.setattr(app.state.webapp_config, "auth_token", "test-bearer-xyz")
    outsider = TestClient(app, client=peer)
    resp = outsider.post("/api/trail/owntracks", headers={**_auth("phone-a"), **headers},
                         json=_location(int(time.time())))
    assert resp.status_code == 403
    assert not store.exists() or _stored(store) == []


def test_a_drive_route_serves_the_phone_aboard_and_the_car(client: TestClient, store: Path, monkeypatch) -> None:
    monkeypatch.setattr("src.devices.car.tesla_auth.is_configured", lambda _cfg: True)
    monkeypatch.setattr(tesla_history.trip_places, "place_label", lambda _position: "Exampleton")
    tesla_history.init_db()
    start = 1_760_000_000
    with tesla_history.connect_store() as conn:
        conn.execute("INSERT INTO drives (start_ts, end_ts, km, anchor_ts) VALUES (?, ?, 22.0, ?)",
                     (start, start + 1200, start - 60))
        conn.commit()
        trail.record_points(conn, [trail.TrailPoint("car", start + t, 10.0 + 0.01 * t / 60, 20.0, 60.0)
                                   for t in range(0, 1201, 240)])
        trail.record_points(conn, [trail.TrailPoint("phone-a", start + t, 10.0 + 0.01 * t / 60, 20.0, 62.0)
                                   for t in range(0, 1201, 30)])

    body = client.get(f"/api/tesla/drives/{start}/route").json()
    trails = {t["device"]: t for t in body["trails"]}
    assert trails["phone-a"]["shown"] and trails["phone-a"]["label"] == "Person A"
    assert not trails["car"]["shown"] and trails["car"]["points"]
    assert body["drive"]["route"]["recorded_by"] == ["Person A"]
    assert body["top_kmh"] == 62.0

    sessions = client.get("/api/tesla/sessions").json()
    assert sessions["drives"][0]["route"]["has_route"] is True
    assert "points" not in sessions["drives"][0]["route"]
    assert client.get(f"/api/tesla/drives/{start + 1}/route").status_code == 404

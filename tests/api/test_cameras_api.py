"""API smoke for the camera (ONVIF) endpoints.

``GET /api/cameras`` + PTZ/preset/snapshot/stream-token routes drive the
camera client and the scoped stream-token middleware. ONVIF/LAN is never
touched — the client is faked throughout.
"""

from __future__ import annotations

from typing import List

import pytest
from fastapi.testclient import TestClient

from src.devices.cameras.camera_client import CameraInfo


def test_cameras_route_runs_with_monkeypatched_onvif(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /api/cameras`` serialises camera state — ONVIF faked, no live camera."""
    cam = CameraInfo(
        id="garden",
        host="192.0.2.20",
        reachable=True,
        manufacturer="REOLINK",
        model="E1 Outdoor Pro",
        firmware="v3.1.0",
        ptz_capable=True,
    )

    async def fake_fetch_cameras() -> List[CameraInfo]:
        return [cam]

    monkeypatch.setattr("app.webapp.routers.security.cameras.fetch_cameras", fake_fetch_cameras)
    monkeypatch.setattr(
        "app.webapp.routers.security.cameras.load_camera_display_names",
        lambda: {"garden": "Garden"},
    )
    monkeypatch.setattr("app.webapp.routers.security.cameras.is_recording", lambda _id: False)

    resp = client.get("/api/cameras")
    assert resp.status_code == 200
    body = resp.json()
    assert body["cameras"][0]["id"] == "garden"
    assert body["cameras"][0]["display_name"] == "Garden"
    assert body["cameras"][0]["model"] == "E1 Outdoor Pro"
    assert body["cameras"][0]["ptz_capable"] is True
    assert body["cameras"][0]["recording"] is False


def test_camera_ptz_route(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """``POST /api/cameras/{id}/ptz`` start/stop drive the client without a camera."""
    calls: List[str] = []

    async def fake_start(camera_id: str, **_kw) -> None:
        calls.append("start:" + camera_id)

    async def fake_stop(camera_id: str, **_kw) -> None:
        calls.append("stop:" + camera_id)

    monkeypatch.setattr("app.webapp.routers.security.cameras.ptz_start", fake_start)
    monkeypatch.setattr("app.webapp.routers.security.cameras.ptz_stop", fake_stop)

    started = client.post("/api/cameras/garden/ptz", json={"action": "start", "direction": "left"})
    stopped = client.post("/api/cameras/garden/ptz", json={"action": "stop"})
    assert started.status_code == 200 and stopped.status_code == 200
    assert calls == ["start:garden", "stop:garden"]


def test_camera_display_name_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``PUT /api/cameras/{id}/display_name`` persists via the rename store."""
    saved: dict = {}
    monkeypatch.setattr(
        "app.webapp.routers.security.cameras.set_camera_display_name",
        lambda cid, name: saved.update({cid: name}),
    )
    resp = client.put("/api/cameras/garden/display_name", json={"display_name": "Patio"})
    assert resp.status_code == 200
    assert resp.json()["display_name"] == "Patio"
    assert saved == {"garden": "Patio"}


def test_camera_stream_token_endpoint_no_auth(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST /api/cameras/stream-token`` returns an empty token when auth is off."""
    from app.webapp.server import app as _app

    monkeypatch.setattr(_app.state.webapp_config, "auth_token", "")
    resp = client.post("/api/cameras/stream-token")
    assert resp.status_code == 200
    body = resp.json()
    assert body["token"] == "" and body["expires_in"] == 0


def test_camera_stream_token_endpoint_issues_verifiable_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth configured the endpoint returns a token that verifies correctly."""
    from app.webapp.server import app as _app
    from src.devices.cameras.camera_token import verify as verify_camera_token

    monkeypatch.setattr(_app.state.webapp_config, "auth_token", "test-bearer-xyz")

    resp = client.post("/api/cameras/stream-token")
    assert resp.status_code == 200
    body = resp.json()
    assert body["expires_in"] == 60
    assert verify_camera_token(body["token"], "test-bearer-xyz") is True
    assert verify_camera_token(body["token"], "wrong-bearer") is False


def test_camera_stream_token_accepted_by_middleware(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Middleware accepts the ``camera_stream`` cookie on stream/snapshot paths only.

    Uses a non-loopback client so the bearer gate is active.
    """
    from fastapi.testclient import TestClient as TC

    from app.webapp.server import app as _app
    from src.devices.cameras.camera_token import issue as issue_camera_token

    monkeypatch.setattr(_app.state.webapp_config, "auth_token", "test-bearer-xyz")
    monkeypatch.setattr(
        "app.webapp.routers.security.cameras.read_last_snapshot",
        lambda _: None,
    )

    remote = TC(_app, client=("192.0.2.1", 12345))

    # No credentials → 401.
    assert remote.get("/api/cameras/garden/last_snapshot").status_code == 401

    # Long-lived bearer via header still accepted (existing path unchanged).
    assert remote.get(
        "/api/cameras/garden/last_snapshot",
        headers={"Authorization": "Bearer test-bearer-xyz"},
    ).status_code == 404  # auth passed, no persisted frame → 404

    # Valid scoped camera_token → auth passes (middleware grants access).
    scoped = issue_camera_token("test-bearer-xyz")
    remote.cookies.set("camera_stream", scoped["token"])
    assert remote.get(
        "/api/cameras/garden/last_snapshot",
    ).status_code == 404  # auth passed, no persisted frame → 404

    # Scoped token must NOT grant access to non-stream paths (e.g. list cameras).
    assert remote.get("/api/cameras").status_code == 401

    # Invalid / garbage cookie → 401.
    remote.cookies.set("camera_stream", "garbage.value")
    assert remote.get(
        "/api/cameras/garden/last_snapshot",
    ).status_code == 401


def test_camera_last_snapshot_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET …/last_snapshot`` serves the persisted frame, 404 when there's none."""
    monkeypatch.setattr(
        "app.webapp.routers.security.cameras.read_last_snapshot",
        lambda cid: b"\xff\xd8jpeg" if cid == "garden" else None,
    )
    hit = client.get("/api/cameras/garden/last_snapshot")
    assert hit.status_code == 200
    assert hit.headers["content-type"] == "image/jpeg"
    assert hit.content == b"\xff\xd8jpeg"
    miss = client.get("/api/cameras/attic/last_snapshot")
    assert miss.status_code == 404


def test_camera_ptz_step_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``POST …/ptz`` with action 'step' drives a single fixed nudge."""
    calls: List[dict] = []

    async def fake_step(camera_id: str, **kw) -> None:
        calls.append({"id": camera_id, **kw})

    monkeypatch.setattr("app.webapp.routers.security.cameras.ptz_step", fake_step)
    resp = client.post("/api/cameras/garden/ptz", json={"action": "step", "direction": "up"})
    assert resp.status_code == 200
    assert calls and calls[0]["id"] == "garden"
    # 'up' maps to a positive tilt at the gentler step speed, no pan.
    assert calls[0]["pan"] == 0.0 and calls[0]["tilt"] > 0.0


def test_camera_ptz_status_and_absolute_routes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET …/ptz/status`` reports coordinates; ``POST …/ptz/absolute`` moves."""
    moves: List[dict] = []

    async def fake_status(camera_id: str) -> dict:
        return {"pan": 0.1, "tilt": -0.2, "zoom": 0.0, "absolute": True,
                "pan_range": [-1.0, 1.0], "tilt_range": [-1.0, 1.0], "zoom_range": [0.0, 1.0]}

    async def fake_absolute(camera_id: str, **kw) -> None:
        moves.append({"id": camera_id, **kw})

    monkeypatch.setattr("app.webapp.routers.security.cameras.get_ptz_status", fake_status)
    monkeypatch.setattr("app.webapp.routers.security.cameras.ptz_absolute", fake_absolute)

    status = client.get("/api/cameras/garden/ptz/status")
    assert status.status_code == 200 and status.json()["pan"] == 0.1
    moved = client.post(
        "/api/cameras/garden/ptz/absolute", json={"pan": 0.5, "tilt": -0.3, "zoom": 0.2}
    )
    assert moved.status_code == 200
    assert moves == [{"id": "garden", "pan": 0.5, "tilt": -0.3, "zoom": 0.2}]


def test_camera_preset_routes(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Presets list / save / goto / delete drive the client without a camera."""
    # The list route overlays the household's own preset names; point that store
    # at an empty file so the assertion never depends on config/ (a clone seeded
    # from the committed sample would otherwise rename "garden::1").
    monkeypatch.setattr(
        "src.devices.cameras.camera_preset_names.DEFAULT_PATH", tmp_path / "camera_preset_names.json"
    )
    store: List[dict] = [{"token": "1", "name": "Position 1"}]
    events: List[str] = []

    async def fake_list(camera_id: str) -> List[dict]:
        return store

    async def fake_set(camera_id: str, name: str) -> dict:
        events.append("set:" + name)
        return {"token": "2", "name": name}

    async def fake_goto(camera_id: str, token: str) -> None:
        events.append("goto:" + token)

    async def fake_remove(camera_id: str, token: str) -> None:
        events.append("remove:" + token)

    monkeypatch.setattr("app.webapp.routers.security.cameras.list_presets", fake_list)
    monkeypatch.setattr("app.webapp.routers.security.cameras.set_preset", fake_set)
    monkeypatch.setattr("app.webapp.routers.security.cameras.goto_preset", fake_goto)
    monkeypatch.setattr("app.webapp.routers.security.cameras.remove_preset", fake_remove)

    listed = client.get("/api/cameras/garden/presets")
    assert listed.status_code == 200 and listed.json()["presets"] == store
    saved = client.post("/api/cameras/garden/presets", json={"name": "Position 2"})
    assert saved.status_code == 200 and saved.json()["token"] == "2"
    gone = client.post("/api/cameras/garden/presets/1/goto")
    removed = client.delete("/api/cameras/garden/presets/1")
    assert gone.status_code == 200 and removed.status_code == 200
    assert events == ["set:Position 2", "goto:1", "remove:1"]


def test_camera_last_snapshot_only_serves_its_own_frame(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """``GET …/last_snapshot`` answers only from a camera's own persisted frame."""
    from src.devices.cameras import camera_ffmpeg

    snaps = tmp_path / "last"
    snaps.mkdir()
    (snaps / "garden.jpg").write_bytes(b"\xff\xd8garden")
    (tmp_path / "other.jpg").write_bytes(b"\xff\xd8other")
    monkeypatch.setattr(camera_ffmpeg, "LAST_SNAPSHOT_DIR", snaps)

    own = client.get("/api/cameras/garden/last_snapshot")
    assert own.status_code == 200
    assert own.content == b"\xff\xd8garden"

    for camera_id in ("..%5Cother", "..%5Clast%5C..%5Cother", "C:%5Cother"):
        resp = client.get(f"/api/cameras/{camera_id}/last_snapshot")
        assert resp.status_code == 404, camera_id
        assert resp.content != b"\xff\xd8other"
    for camera_id in ("../other", "..\\other", "C:other", "", ".", ".."):
        assert camera_ffmpeg.last_snapshot_path(camera_id) is None, camera_id


def test_camera_stream_maps_a_failing_camera_to_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A camera that cannot resolve its stream fails before the 200 goes out."""
    from src.devices.cameras.camera_client import CameraConfigError

    async def _frames(camera_id: str):
        raise CameraConfigError("no stream for " + camera_id)
        yield b""  # pragma: no cover - makes this an async generator

    monkeypatch.setattr("app.webapp.routers.security.cameras.mjpeg_frames", _frames)

    resp = client.get("/api/cameras/ghost/stream")
    assert resp.status_code == 503
    assert "ghost" in resp.json()["detail"]

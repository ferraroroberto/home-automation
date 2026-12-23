"""A credential never travels in a URL: the query string is no way to sign in.

Remote callers present ``Authorization: Bearer`` (or the scoped camera cookie on the two
image paths). The same value in ``?token=`` or ``?secret=`` is refused, and every response
carries the framing/sniffing/Referer headers.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

_BEARER = "test-bearer-xyz"


@pytest.fixture()
def remote(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from app.webapp.server import app as _app

    monkeypatch.setattr(_app.state.webapp_config, "auth_token", _BEARER)
    return TestClient(_app, client=("192.0.2.1", 12345))


def test_bearer_in_query_string_is_refused(remote: TestClient) -> None:
    assert remote.get("/api/units", params={"token": _BEARER}).status_code == 401


def test_bearer_header_is_still_accepted(remote: TestClient) -> None:
    resp = remote.get("/api/version", headers={"Authorization": f"Bearer {_BEARER}"})
    assert resp.status_code == 200


def test_presence_webhook_secret_in_query_string_is_refused(
    remote: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.webapp.routers.presence.presence._webhook_secret", lambda: "s3cret")
    body = {"person_id": "p", "state": "home"}
    assert remote.post("/api/presence/webhook", params={"secret": "s3cret"}, json=body).status_code == 401


def test_presence_webhook_secret_in_header_is_accepted(
    remote: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.webapp.routers.presence.presence._webhook_secret", lambda: "s3cret")
    monkeypatch.setattr("app.webapp.routers.presence.presence.set_person_state", _fake_person)
    body = {"person_id": "p", "state": "home"}
    resp = remote.post("/api/presence/webhook", headers={"X-Presence-Secret": "s3cret"}, json=body)
    assert resp.status_code == 200


def _fake_person(person_id: str, state: str):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    return SimpleNamespace(person_id=person_id, state=state, updated_at=datetime.now(timezone.utc))


def test_camera_scoped_token_in_query_string_is_refused(
    remote: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.devices.cameras.camera_token import issue

    monkeypatch.setattr("app.webapp.routers.security.cameras.read_last_snapshot", lambda _: None)
    scoped = issue(_BEARER)["token"]
    resp = remote.get("/api/cameras/garden/last_snapshot", params={"camera_token": scoped})
    assert resp.status_code == 401


def test_stream_token_endpoint_sets_a_scoped_cookie_not_a_url_credential(
    remote: TestClient,
) -> None:
    resp = remote.post("/api/cameras/stream-token", headers={"Authorization": f"Bearer {_BEARER}"})
    assert resp.status_code == 200
    cookie = resp.headers["set-cookie"].lower()
    assert "camera_stream=" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/api/cameras/" in cookie


def test_security_headers_are_on_every_response(remote: TestClient) -> None:
    for resp in (remote.get("/healthz"), remote.get("/api/units")):
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "same-origin"

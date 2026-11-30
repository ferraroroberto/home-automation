"""``GET /api/google/connection``: what this app declares to the vendored route.

The probe itself is the vendored component's; it is replaced here, so no token
is read and no call leaves the process.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import src.google_connection_routes as routes
from src.google_oauth import CALENDAR_EVENTS, ConnectionStatus
from src.presence import calendar_write


def test_the_app_declares_its_one_calendar_grant(client: TestClient, monkeypatch) -> None:
    probed = []

    def _fake_status(token_path, scopes, **_probe) -> ConnectionStatus:
        probed.append((token_path, tuple(scopes)))
        return ConnectionStatus("missing", None, (), None, "internal detail")

    monkeypatch.setattr(routes, "connection_status", _fake_status)

    resp = client.get("/api/google/connection")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert resp.json() == {
        "connections": [
            {
                "id": "calendar",
                "label": "Google Calendar",
                "state": "missing",
                "account": None,
                "scopes": [],
                "last_success": None,
                "consent_command": calendar_write.CONSENT_COMMAND,
            }
        ]
    }
    # Its own token, with the one scope it needs.
    assert probed == [(calendar_write.TOKEN_PATH, (CALENDAR_EVENTS,))]


def test_the_route_is_refused_without_the_token_off_this_pc(monkeypatch) -> None:
    from app.webapp.server import app

    monkeypatch.setattr(routes, "connection_status", lambda *a, **k: None)
    monkeypatch.setattr(app.state.webapp_config, "auth_token", "synthetic-token")
    remote = TestClient(app, client=("192.0.2.10", 50000))

    assert remote.get("/api/google/connection").status_code == 401

"""Settings › Security: the vendored password route as this app mounts it.

The route itself is tested in project-scaffolding. These cover what is this
app's: the guard, the mount order against the alarm's `/api/security/{action}`,
the legacy plaintext password, and a password set here signing in at once.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import password

_PATH = "/api/security/password"
_TOKEN = "test-bearer-xyz"
_NEW = "correct horse battery 42"


@pytest.fixture()
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from app.webapp.server import app as _app

    monkeypatch.setenv(password.ENV_VAR, str(tmp_path / "app_password.json"))
    monkeypatch.setattr(_app.state.webapp_config, "auth_token", _TOKEN)
    monkeypatch.setattr(_app.state.webapp_config, "auth_password", "")
    return _app


@pytest.fixture()
def phone(app) -> TestClient:
    return TestClient(app, client=("192.0.2.77", 12345))


def _bearer() -> dict:
    return {"Authorization": f"Bearer {_TOKEN}"}


def test_a_password_set_here_signs_in_without_a_restart(
    phone: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    assert phone.get(_PATH, headers=_bearer()).json() == {"configured": False}

    # A 200 with this body also proves the alarm's `{action}` route did not take the POST.
    saved = phone.post(_PATH, json={"password": _NEW}, headers=_bearer())
    assert saved.status_code == 200
    assert saved.json() == {"restart_needed": False, "access_token_created": False}

    assert phone.get(_PATH, headers=_bearer()).json() == {"configured": True}
    assert phone.post("/api/login", json={"password": _NEW}).json() == {"token": _TOKEN}
    assert _NEW not in saved.text
    assert _NEW not in caplog.text
    assert _NEW not in Path(password.password_file()).read_text(encoding="utf-8")


def test_the_legacy_password_counts_as_set_and_is_replaced(
    app, phone: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app.state.webapp_config, "auth_password", "old-plaintext")
    assert phone.get(_PATH, headers=_bearer()).json() == {"configured": True}

    assert phone.post(_PATH, json={"password": _NEW}, headers=_bearer()).status_code == 200
    assert phone.post("/api/login", json={"password": _NEW}).status_code == 200
    assert phone.post("/api/login", json={"password": "old-plaintext"}).status_code == 401


def test_a_remote_caller_without_the_token_cannot_set_it(phone: TestClient) -> None:
    assert phone.get(_PATH).status_code == 401
    assert phone.post(_PATH, json={"password": _NEW}).status_code == 401
    assert not password.is_configured()


def test_the_first_password_creates_the_access_token(
    app, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from src import webapp_config

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(webapp_config, "DEFAULT_CONFIG_PATH", tmp_path / "webapp_config.json")
    monkeypatch.setattr(app.state.webapp_config, "auth_token", "")
    # With no token only this PC reaches the app, so the save comes from loopback.
    this_pc = TestClient(app, client=("127.0.0.1", 50000))
    phone = TestClient(app, client=("192.0.2.77", 12345))

    saved = this_pc.post(_PATH, json={"password": _NEW})
    assert saved.json() == {"restart_needed": False, "access_token_created": True}

    token = app.state.webapp_config.auth_token
    assert token and token not in saved.text and token not in caplog.text
    assert webapp_config.load_webapp_config().auth_token == token
    assert phone.post("/api/login", json={"password": _NEW}).json() == {"token": token}

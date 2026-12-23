"""Where the webapp listens and who signs in: the app's inputs to the vendored ``src/remote_bind.py`` rule.

Each state is proved with a real socket on a real certificate in a temporary
folder: loopback until a password is set, every interface over HTTPS after, and
a caller from another address signing in.
"""

from __future__ import annotations

import socket
import ssl
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.webapp import bind as webapp_bind
from app.webapp.middleware import BearerTokenMiddleware, is_pc_itself
from app.webapp.routers.system import auth
from src import remote_bind
from src.local_caller import PROXY_HEADERS
from src.webapp_config import WebappConfig


@pytest.fixture(autouse=True)
def _local_names(monkeypatch):
    """The leaf names loopback only: listing this PC's addresses is a lookup tests may not make."""
    monkeypatch.setattr(remote_bind, "machine_names", lambda extra=(): ["localhost", remote_bind.LOOPBACK])


@pytest.fixture
def password_state(monkeypatch):
    """Set whether the app password is stored, without touching the real hash file."""

    def _set(configured: bool) -> None:
        monkeypatch.setattr(webapp_bind.password, "is_configured", lambda legacy="", path=None: configured)

    return _set


@pytest.fixture
def certs(tmp_path: Path) -> Path:
    """An empty certificate folder; the suite's own files share ``tmp_path``."""
    return tmp_path / "certificates"


def _resolve(certs: Path, **cfg) -> remote_bind.Bind:
    return webapp_bind.resolve_webapp_bind(WebappConfig(port=18447, **cfg), cert_dir=certs)


def test_no_password_stays_on_loopback_and_makes_no_certificate(certs, password_state):
    password_state(False)

    bind = _resolve(certs, auth_token="tok")

    assert (bind.host, bind.state, bind.scheme) == (remote_bind.LOOPBACK, remote_bind.STATE_NO_PASSWORD, "http")
    assert not certs.exists()


def test_a_password_without_the_access_token_stays_on_loopback(certs, password_state):
    """The token is the sign-in gate: with none, opening the app would open it unguarded."""
    password_state(True)

    bind = _resolve(certs, auth_token="")

    assert (bind.host, bind.state) == (remote_bind.LOOPBACK, remote_bind.STATE_NO_PASSWORD)


def test_a_password_and_no_certificate_serves_every_interface_over_a_self_signed_leaf(certs, password_state):
    password_state(True)

    bind = _resolve(certs, auth_token="tok")

    assert (bind.host, bind.state, bind.scheme) == ("0.0.0.0", remote_bind.STATE_SELF_SIGNED, "https")
    assert (certs / "cert.pem").is_file() and (certs / "key.pem").is_file()
    flags = bind.serve_args()
    assert flags[flags.index("--host") + 1] == "0.0.0.0"
    assert flags[flags.index("--ssl-certfile") + 1] == str(certs / "cert.pem")


def test_a_second_resolve_reuses_the_leaf(certs, password_state):
    password_state(True)
    _resolve(certs, auth_token="tok")
    first = (certs / "cert.pem").read_bytes()

    _resolve(certs, auth_token="tok")

    assert (certs / "cert.pem").read_bytes() == first


def test_remote_access_off_stays_on_loopback_even_with_a_password(certs, password_state):
    password_state(True)

    bind = _resolve(certs, auth_token="tok", remote_access=False)

    assert (bind.host, bind.state) == (remote_bind.LOOPBACK, remote_bind.STATE_OFF)
    assert not certs.exists()


def test_an_unusable_pair_keeps_the_app_on_loopback(certs, password_state):
    password_state(True)
    certs.mkdir()
    (certs / "cert.pem").write_text("not a certificate", encoding="utf-8")
    (certs / "key.pem").write_text("not a key", encoding="utf-8")

    bind = _resolve(certs, auth_token="tok")

    assert (bind.host, bind.state) == (remote_bind.LOOPBACK, remote_bind.STATE_NO_CERT)


def _serve_over_tls(bind: remote_bind.Bind) -> tuple[socket.socket, threading.Thread]:
    """A listener on ``bind``'s certificate that answers one line, so a client can complete a handshake."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(bind.cert, bind.key)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def accept() -> None:
        conn, _ = listener.accept()
        try:
            with context.wrap_socket(conn, server_side=True) as tls:
                tls.sendall(b"ok")
        except ssl.SSLError:
            pass  # the refusing client walks away mid-handshake, which is the point of that half

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    return listener, thread


def test_the_self_signed_leaf_is_accepted_once_trusted_and_refused_before(certs, password_state):
    """A browser's Proceed is the trust step; the leaf names this PC's addresses."""
    password_state(True)
    bind = _resolve(certs, auth_token="tok")
    listener, thread = _serve_over_tls(bind)
    try:
        port = listener.getsockname()[1]
        refusing = ssl.create_default_context()
        with pytest.raises(ssl.SSLError):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
                refusing.wrap_socket(raw, server_hostname="localhost")
    finally:
        listener.close()
        thread.join(timeout=5)

    listener, thread = _serve_over_tls(bind)
    try:
        port = listener.getsockname()[1]
        trusting = ssl.create_default_context(cafile=str(bind.cert))
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with trusting.wrap_socket(raw, server_hostname="localhost") as tls:
                assert tls.recv(2) == b"ok"
    finally:
        listener.close()
        thread.join(timeout=5)


def _request(host, headers=None):
    client = type("C", (), {"host": host})() if host is not None else None
    return type("R", (), {"client": client, "headers": headers or {}})()


@pytest.mark.parametrize("client", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_this_pc_signs_in_nowhere(client):
    request = _request(client)

    assert is_pc_itself(request) is True


@pytest.mark.parametrize("client", ["192.0.2.10", "100.64.0.9", "localhost", "", None])
def test_every_other_caller_signs_in_and_an_unknown_one_included(client):
    request = _request(client)

    assert is_pc_itself(request) is False


@pytest.mark.parametrize("header", PROXY_HEADERS)
def test_a_loopback_request_a_proxy_stamped_is_not_this_pc(header):
    assert is_pc_itself(_request("127.0.0.1", {header: "203.0.113.7"})) is False


def _app_with_gate() -> FastAPI:
    app = FastAPI()
    app.add_middleware(BearerTokenMiddleware, get_token=lambda: "tok")

    @app.get("/api/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    return app


def test_a_remote_caller_needs_the_token_and_the_pc_does_not():
    app = _app_with_gate()

    this_pc = TestClient(app, client=("127.0.0.1", 50000))
    other = TestClient(app, client=("192.0.2.10", 50000))

    assert this_pc.get("/api/ping").status_code == 200
    assert other.get("/api/ping").status_code == 401
    assert other.get("/api/ping", headers={"Authorization": "Bearer tok"}).status_code == 200


def test_settings_route_names_the_state_the_launcher_resolved(monkeypatch):
    app = FastAPI()
    app.include_router(auth.router)
    client = TestClient(app)

    monkeypatch.delenv(webapp_bind.REMOTE_STATE_ENV, raising=False)
    assert client.get("/api/remote-access").json() == {"state": None, "remote": False, "hint": ""}

    monkeypatch.setenv(webapp_bind.REMOTE_STATE_ENV, remote_bind.STATE_NO_PASSWORD)
    answer = client.get("/api/remote-access").json()
    assert answer["state"] == remote_bind.STATE_NO_PASSWORD
    assert answer["remote"] is False
    assert answer["hint"] == remote_bind.hint(remote_bind.STATE_NO_PASSWORD)

    monkeypatch.setenv(webapp_bind.REMOTE_STATE_ENV, remote_bind.STATE_SELF_SIGNED)
    assert client.get("/api/remote-access").json()["remote"] is True

    monkeypatch.setenv(webapp_bind.REMOTE_STATE_ENV, "invented")
    assert client.get("/api/remote-access").json()["state"] is None


def test_started_state_ignores_a_value_the_rule_does_not_define(monkeypatch):
    monkeypatch.setenv(webapp_bind.REMOTE_STATE_ENV, "invented")

    assert webapp_bind.started_state() is None


@pytest.mark.parametrize("header", PROXY_HEADERS)
def test_a_proxy_forwarded_loopback_request_still_needs_the_token(header):
    app = _app_with_gate()
    forwarded = TestClient(app, client=("127.0.0.1", 50000))

    assert forwarded.get("/api/ping", headers={header: "203.0.113.7"}).status_code == 401
    assert forwarded.get("/api/ping", headers={header: "203.0.113.7", "Authorization": "Bearer tok"}).status_code == 200

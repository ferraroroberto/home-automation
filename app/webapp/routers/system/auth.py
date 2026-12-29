"""Password → bearer-token login, the remote-access state, plus the dedicated auth-attempt log."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, FastAPI, HTTPException, Request

from app.webapp.bind import started_state
from app.webapp.middleware import is_pc_itself
from src import password, remote_bind
from src.login_alert import build_login_alert
from src.login_lockout import LockoutAlert, LoginLockout, retry_after_header
from src.notify import Notifier
from src.notify_config import build_attention_notifier
from src.runtime_files import log_path
from src.safe_files.safe_body import limited_json
from src.webapp_config import WebappConfig, load_webapp_config, save_webapp_config

#: A sign-in body holds one password.
MAX_BODY_BYTES = 16 * 1024

logger = logging.getLogger(__name__)

router = APIRouter()


def store_access_token(app: FastAPI, token: str) -> None:
    """Persist a new access token and hand it to the running app, so sign-in works without a restart."""
    # Re-read the file so every other setting stays as it is on disk.
    cfg = load_webapp_config()
    cfg.auth_token = token
    save_webapp_config(cfg)
    app.state.webapp_config.auth_token = token

# Dedicated logger for password attempts — written to webapp/auth.log so
# failed attempts are easy to find without scrolling the full server log.
auth_logger = logging.getLogger("home_automation.auth")
_AUTH_LOG_PATH = log_path("auth.log")


def ensure_auth_log_handler() -> None:
    """Attach the webapp/auth.log file handler to ``auth_logger`` once."""
    if any(
        isinstance(h, logging.FileHandler)
        and Path(h.baseFilename).resolve() == _AUTH_LOG_PATH.resolve()
        for h in auth_logger.handlers
    ):
        return
    try:
        _AUTH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(_AUTH_LOG_PATH, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        auth_logger.addHandler(fh)
        auth_logger.setLevel(logging.INFO)
    except OSError as exc:
        logger.warning("⚠️  Could not open %s: %s", _AUTH_LOG_PATH, exc)


def make_login_alert(
    notifier_factory: Callable[[], Optional[Notifier]] = build_attention_notifier,
) -> Callable[[LockoutAlert], None]:
    """The lock-out's ``on_alert``: one message to the ``coding alerts`` chat, sent by the vendored login alert."""
    # term-app-exempt: this app's fixed identifier
    return build_login_alert("home-automation", notifier_factory)


def build_login_lockout() -> LoginLockout:
    """One lock-out per app, stored on ``app.state`` by ``create_app``."""
    return LoginLockout(on_alert=make_login_alert())


async def _maybe_json(request: Request) -> Dict[str, Any]:
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = await limited_json(request, MAX_BODY_BYTES)
            return data if isinstance(data, dict) else {}
        except HTTPException:  # over the limit: tell the caller
            raise
        except Exception:
            return {}
    return {}


@router.get("/api/remote-access")
def remote_access() -> Dict[str, Any]:
    """Whether other devices can open the app, for Settings.

    ``state`` is the one the launcher started the app in, null when the app was
    not started through it (a bare ``uvicorn``, a test): nothing is known, so
    nothing is claimed.
    """
    state = started_state()
    return {
        "state": state,
        "remote": state in remote_bind.REMOTE_STATES,
        "hint": remote_bind.hint(state) if state else "",
    }


@router.post("/api/login")
async def login(request: Request) -> Dict[str, Any]:
    cfg: WebappConfig = request.app.state.webapp_config
    client_host = request.client.host if request.client else "?"
    lockout: LoginLockout = request.app.state.login_lockout
    exempt = is_pc_itself(request)
    wait = 0.0 if exempt else lockout.retry_after(client_host)
    if wait > 0:
        auth_logger.warning("🔒 Login from %s refused: locked out", client_host)
        raise HTTPException(
            status_code=429, detail="too many attempts", headers=retry_after_header(wait)
        )
    if not password.is_configured(legacy=cfg.auth_password):
        auth_logger.info(
            "⚠️  Login attempt from %s but no password configured", client_host
        )
        raise HTTPException(status_code=503, detail="password auth not configured")
    if not cfg.auth_token:
        auth_logger.info(
            "⚠️  Login attempt from %s but no auth_token configured", client_host
        )
        raise HTTPException(status_code=503, detail="bearer token not configured")
    body = await _maybe_json(request)
    presented = str(body.get("password") or "")
    if not password.check_password(presented, legacy=cfg.auth_password):
        auth_logger.warning(
            "🚨 Failed password attempt from %s (presented %d chars)",
            client_host, len(presented),
        )
        if not exempt:
            lockout.record_failure(client_host)
        raise HTTPException(status_code=401, detail="bad password")
    lockout.reset(client_host)
    auth_logger.info("🔓 Password login from %s", client_host)
    return {"token": cfg.auth_token}

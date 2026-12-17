"""Where the webapp listens: this app's inputs to the vendored ``src/remote_bind.py`` rule.

The tray's manager and ``scripts/webapp.bat`` both start the server through
this module, so host, scheme and certificate come from the one rule and never
from a per-launcher choice::

    bind = resolve_webapp_bind()            # makes the self-signed leaf when remote access needs one
    cmd = [..., *bind.serve_args()]         # --host --port [--ssl-certfile --ssl-keyfile]
    env[REMOTE_STATE_ENV] = bind.state      # what Settings tells the owner

``python -m app.webapp.bind serve`` is the headless launcher: it resolves, then
runs :mod:`app.webapp.serve` in this process.

The server process cannot re-derive the decision (it would make a certificate
as an import side effect, and a bare ``uvicorn`` run would report a bind it
never had), so the launcher hands it over in :data:`REMOTE_STATE_ENV`. A process
started any other way has no state, and Settings says nothing about remote access.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Optional

from app.webapp.event_loop import LOOP_FACTORY
from src import password, remote_bind
from src.webapp_config import WebappConfig, load_webapp_config

logger = logging.getLogger(__name__)

REMOTE_STATE_ENV = "HOME_AUTOMATION_REMOTE_STATE"
_KNOWN_STATES = frozenset(remote_bind.HINTS)


def resolve_webapp_bind(cfg: Optional[WebappConfig] = None, cert_dir: Optional[Path] = None) -> remote_bind.Bind:
    """The bind for ``cfg`` (the stored webapp config by default), with the certificate in ``cert_dir``.

    The password counts as set only when the access token exists too: the
    sign-in gate is the token, so a password alone would open the app to every
    device with nothing in front of it.
    """
    cfg = cfg or load_webapp_config()
    password_set = password.is_configured(legacy=cfg.auth_password)
    if password_set and not cfg.auth_token:
        logger.warning("⚠️ a password is set but the access token is not, so the app stays on this PC: set the password again in Settings")
        password_set = False
    bind = remote_bind.resolve_bind(
        cfg.port,
        remote_access=cfg.remote_access,
        password_set=password_set,
        cert_dir=cert_dir or remote_bind.CERT_DIR,
    )
    logger.info(f"ℹ️ remote access: {bind.state} ({remote_bind.hint(bind.state)})")
    return bind


def started_state() -> Optional[str]:
    """The state the launcher resolved, or None when this process was not started through it."""
    state = os.environ.get(REMOTE_STATE_ENV, "")
    return state if state in _KNOWN_STATES else None


def serve_args(bind: remote_bind.Bind, server: str, log_level: str = "warning") -> list[str]:
    """The ``python -m app.webapp.serve`` flags for ``bind``."""
    return [*bind.serve_args(), "--log-level", log_level, "--loop", LOOP_FACTORY, "--server", server]


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args != ["serve"]:
        sys.stderr.write("usage: python -m app.webapp.bind serve\n")
        return 2
    cfg = load_webapp_config()
    bind = resolve_webapp_bind(cfg)
    # serve.main sets the log level, so the launcher prints what the owner needs to see itself.
    sys.stderr.write(f"remote access: {bind.state} ({remote_bind.hint(bind.state)})\n")
    os.environ[REMOTE_STATE_ENV] = bind.state
    from app.webapp import serve  # noqa: PLC0415 - the tray imports this module and needs no server stack

    return serve.main(serve_args(bind, cfg.server))


if __name__ == "__main__":
    sys.exit(main())

"""Webapp configuration + secrets loader.

Holds the FastAPI webapp's port, whether remote access is on, and the optional auth gate
(`auth_token`, and the legacy plaintext `auth_password` that `src/password.py`
checks until its own hash is stored). Authored by `scripts/gen_token.py`
and read by the
server at boot. Kept out of `melcloud_client.py` because that module is
the UI-free MELCloud core and must not grow webapp concerns.

The real `config/webapp_config.json` is gitignored (it carries
secrets); `config/webapp_config.sample.json` is committed as the
template. A missing file is not an error — first run uses the defaults.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode, urlparse, urlunparse

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.remote_bind import DEFAULT_REMOTE_ACCESS, remote_access_enabled
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger("melcloud.webapp_config")

DEFAULT_CONFIG_PATH = CONFIG_DIR / "webapp_config.json"

DEFAULT_PORT = 8447


@dataclass
class WebappConfig:
    """User-authored, persisted webapp settings."""

    port: int = DEFAULT_PORT
    # Where the app listens comes from src/remote_bind.py; this only turns remote access off.
    remote_access: bool = DEFAULT_REMOTE_ACCESS
    # hypercorn serves HTTP/2 over the certificate; uvicorn is the HTTP/1.1 fallback.
    server: str = "hypercorn"
    # Bearer token enforced when the request did NOT come from a loopback
    # IP. Empty string disables enforcement entirely.
    auth_token: str = ""
    # Optional password gate that hands the bearer token back to the
    # browser when typed correctly — lets a fresh device (e.g. an iOS
    # PWA whose storage is partitioned from Safari) bootstrap without a
    # tokenised URL.
    auth_password: str = ""


def load_webapp_config(path: Optional[Path] = None) -> WebappConfig:
    """Load the webapp config, falling back to defaults if the file is missing.

    Raises :class:`~src._schedule_store.StoreUnreadableError` when the file
    exists but can't be read — `scripts/gen_token.py` patches and saves
    this return value whole,
    so a transient failure here would otherwise get saved back over a real
    ``auth_token``/``auth_password``.
    """
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    raw = read_json(target, None)
    if raw is None:
        logger.info(
            "📂 webapp_config not found at %s, using defaults", target
        )
        return WebappConfig()

    cfg = WebappConfig(
        port=int(raw.get("port", DEFAULT_PORT)),
        remote_access=remote_access_enabled(raw),
        server=str(raw.get("server", "hypercorn")),
        auth_token=str(raw.get("auth_token", "")),
        auth_password=str(raw.get("auth_password", "")),
    )
    _validate(cfg)
    return cfg


def save_webapp_config(cfg: WebappConfig, path: Optional[Path] = None) -> Path:
    """Atomically write the config back to disk."""
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    payload = {
        "port": cfg.port,
        "remote_access": cfg.remote_access,
        "server": cfg.server,
        "auth_token": cfg.auth_token,
        "auth_password": cfg.auth_password,
    }

    # Matches the original bare json.dumps(payload, indent=2): ensure_ascii=True.
    write_json_atomic(target, payload, ensure_ascii=True)
    logger.info("💾 Saved webapp_config to %s", target)
    return target


def append_auth_token(url: str, token: Optional[str]) -> str:
    """Return ``url`` with ``?token=<token>`` appended when ``token`` is set."""
    if not token:
        return url
    parsed = urlparse(url)
    extra = urlencode({"token": token})
    new_query = f"{parsed.query}&{extra}" if parsed.query else extra
    return urlunparse(parsed._replace(query=new_query))


def _validate(cfg: WebappConfig) -> None:
    if not (1 <= cfg.port <= 65535):
        raise ValueError(f"port out of range: {cfg.port}")
    if cfg.server not in ("hypercorn", "uvicorn"):
        raise ValueError(f"invalid server: {cfg.server!r}")

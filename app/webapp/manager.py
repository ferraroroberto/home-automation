"""Webapp process manager — adopt-or-spawn for the HTTP/2 webapp.

Adapted from the canonical fleet manager (voice-transcriber):

- ``status()`` checks ``GET /healthz`` and a low-level TCP probe.
- ``start()`` adopts an already-listening webapp (no second spawn) or
  spawns ``python -m app.webapp.serve`` from this venv.
- ``stop()`` only terminates a process this manager spawned. An
  externally started uvicorn is left alone.

Used by the tray so launching ``tray.bat`` brings up the webapp.
Standalone ``webapp.bat`` is the "server only, no tray" alternative.

Two adaptations to this repo's shape vs the canonical sister managers:

* The port is read from this repo's existing
  :func:`src.webapp_config.load_webapp_config`, not a separate AppConfig, and
  the host, scheme and certificate come from :mod:`app.webapp.bind`, never from
  a setting of the manager's own.
* The readiness probe uses stdlib ``urllib`` + an unverified SSL context
  rather than ``requests``, so the tray adds only the two dependencies the
  issue calls for (``pystray`` + ``Pillow``).
"""

from __future__ import annotations

# Standard library imports
import logging
import os
import signal
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

# Local imports
from app.tray.single_instance import cross_process_lock
from app.webapp.bind import REMOTE_STATE_ENV, resolve_webapp_bind, serve_args
from src.no_window import NO_WINDOW
from src.remote_bind import CERT_DIR, CERT_NAME, KEY_NAME, LOOPBACK, Bind
from src.webapp_config import load_webapp_config

logger = logging.getLogger(__name__)

OWNERSHIP_NONE = "none"
OWNERSHIP_OURS = "ours"
OWNERSHIP_EXTERNAL = "external"

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class WebappStartupPending(RuntimeError):
    """``_wait_until_ready()`` gave up, but the spawned process is still
    alive — distinct from a real failure. On a boot-storm
    cold start this app has been observed taking ~20 minutes to bind its
    port even though ``startup_timeout_seconds`` (15s) is comfortably
    enough on a warm start. A caller catching this specifically (rather
    than the plain ``RuntimeError`` used for "process already exited")
    knows it's still worth watching rather than reporting a hard failure.
    """


@dataclass(frozen=True)
class WebappManagerConfig:
    """Runtime knobs; the port comes from config/webapp_config.json."""

    port: int = 8447
    startup_timeout_seconds: float = 15.0
    request_timeout_seconds: float = 1.0
    poll_interval_seconds: float = 0.4
    # hypercorn serves HTTP/2 over the certificate; uvicorn is the HTTP/1.1 fallback.
    server: str = "hypercorn"


@dataclass
class WebappStatus:
    running: bool
    ownership: str
    pid: Optional[int]
    port: int
    base_url: str  # https://… when cert exists, http://… otherwise
    detail: str


def load_config() -> WebappManagerConfig:
    """Build the manager config from the repo's webapp_config loader."""
    cfg = load_webapp_config()
    return WebappManagerConfig(port=cfg.port, server=cfg.server)


def cert_present() -> bool:
    """Whether a certificate pair is on disk; reading it never makes one."""
    return (CERT_DIR / CERT_NAME).exists() and (CERT_DIR / KEY_NAME).exists()


# gen_tailscale_cert.py --check runs synchronously before uvicorn binds, so
# this has to be generous enough for a real ACME round-trip (seconds, not
# minutes) to finish without ever stalling boot on a stuck tailscale daemon.
_RENEW_CHECK_TIMEOUT_S = 60


def _renew_tailscale_cert() -> None:
    """Best-effort auto-renew of the Tailscale (Let's Encrypt) cert before spawn.

    Mirrors the ``webapp.bat`` ``--check`` hook so the tray-owned boot path also
    self-heals a cert expiring within 30 days. No-op when the cert is missing or
    is not a ``.ts.net`` cert. Never raises — a renewal hiccup can't block the
    webapp from starting — but a renewal that *was* due and failed is logged at
    warning level (exit code + any ``[WARN]``/``[INFO]`` output) rather than
    silently discarded: under the ``pythonw`` tray this call's own stdout/
    stderr never reaches a console, so a lost failure here would leave no
    trace anywhere until the cert actually expired.
    """
    script = PROJECT_ROOT / "scripts" / "gen_tailscale_cert.py"
    if not script.exists():
        return
    try:
        result = subprocess.run(
            [sys.executable, str(script), "--check"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=_RENEW_CHECK_TIMEOUT_S,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("⚠️  Tailscale cert renew check failed: %s", exc)
        return
    if result.returncode != 0:
        detail = (result.stdout or result.stderr or "").strip()
        logger.warning(
            "⚠️  Tailscale cert renewal failed (exit %s): %s",
            result.returncode,
            detail,
        )


def _probe_url(scheme: str, port: int) -> str:
    """Every bind answers on loopback, so that is where a local probe connects."""
    return f"{scheme}://{LOOPBACK}:{port}"


class WebappManager:
    """Start / stop / health-check the webapp process."""

    def __init__(self, config: Optional[WebappManagerConfig] = None) -> None:
        self.config = config or WebappManagerConfig()
        self._proc: Optional[subprocess.Popen] = None
        # What the last start resolved, and which scheme last answered /healthz:
        # the scheme depends on the bind, not on whether a certificate is on disk.
        self._bind: Optional[Bind] = None
        self._answered_scheme: Optional[str] = None
        # Verification is off for the loopback health probe regardless of cert
        # source (we are the server, not a remote client; the Tailscale cert is
        # issued for the .ts.net name, not 127.0.0.1).
        self._ssl_ctx = ssl.create_default_context()
        self._ssl_ctx.check_hostname = False
        # probe-fake-exempt: comment-only change, the probe itself is untouched
        # security-exempt: this app's own server on 127.0.0.1, whose certificate names the tailnet host
        self._ssl_ctx.verify_mode = ssl.CERT_NONE

    @property
    def scheme(self) -> str:
        if self._answered_scheme:
            return self._answered_scheme
        if self._bind:
            return self._bind.scheme
        return "https" if cert_present() else "http"

    @property
    def base_url(self) -> str:
        return _probe_url(self.scheme, self.config.port)

    def is_reachable(self) -> bool:
        for scheme in ("https", "http"):
            url = _probe_url(scheme, self.config.port) + "/healthz"
            try:
                ctx = self._ssl_ctx if scheme == "https" else None
                # security-exempt: fixed loopback address of this app's own listener, never a caller's URL
                with urllib.request.urlopen(
                    url, timeout=self.config.request_timeout_seconds, context=ctx
                ) as resp:
                    if resp.status == 200:
                        self._answered_scheme = scheme
                        return True
            except (urllib.error.URLError, OSError, ValueError):
                continue
        return False

    def is_port_in_use(self) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            return s.connect_ex((LOOPBACK, self.config.port)) == 0

    def status(self) -> WebappStatus:
        running_here = self._proc is not None and self._proc.poll() is None
        reachable = self.is_reachable() or self.is_port_in_use()

        if running_here:
            # A live child is ours even before it binds: reporting a slow boot
            # as "not running" would let stop() skip it (orphaned on Quit) and
            # start()/restart() spawn a second process over it.
            return WebappStatus(
                running=True,
                ownership=OWNERSHIP_OURS,
                pid=self._proc.pid,
                port=self.config.port,
                base_url=self.base_url,
                detail=(
                    "running (started by this process)"
                    if reachable
                    else "starting (started by this process, not yet reachable)"
                ),
            )
        if reachable:
            return WebappStatus(
                running=True,
                ownership=OWNERSHIP_EXTERNAL,
                pid=None,
                port=self.config.port,
                base_url=self.base_url,
                detail="running (external — adopted)",
            )
        return WebappStatus(
            running=False,
            ownership=OWNERSHIP_NONE,
            pid=None,
            port=self.config.port,
            base_url=self.base_url,
            detail="not running",
        )

    def start(self, wait: bool = True) -> WebappStatus:
        # Race-safe adopt-or-spawn: serialize the
        # status()-then-Popen critical section across processes so two trays
        # starting at once cannot both spawn uvicorn. The loser blocks, then
        # re-checks below and adopts the now-listening webapp. The lock is held
        # through _wait_until_ready so a serialized caller sees a bound port.
        # cross_process_lock fails open (Windows mutex glitch / non-Windows), so
        # it never blocks startup. Vendored byte-identical from the scaffold.
        # term-app-exempt: this app's fixed identifier
        with cross_process_lock(rf"Global\home-automation-webapp-start-{self.config.port}"):
            current = self.status()
            if current.running and current.ownership == OWNERSHIP_OURS:
                logger.info(f"ℹ️  Webapp already {current.detail}")
                return current
            if current.running:
                logger.info(f"🔗 Adopting external webapp at {current.base_url}")
                return current

            _renew_tailscale_cert()
            bind = resolve_webapp_bind()
            self._bind = bind
            self._answered_scheme = None
            cmd = self._build_command(bind)
            logger.info(f"🚀 Starting webapp: {' '.join(cmd)}")

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env[REMOTE_STATE_ENV] = bind.state
            # The tray serves the live instance: opt it into the automation
            # engines. No other boot sets this, so none runs them.
            env["HOME_AUTOMATION_ENGINES"] = "1"

            try:
                popen_kwargs: Dict[str, Any] = dict(
                    cwd=str(PROJECT_ROOT),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                if sys.platform == "win32":
                    # CREATE_NEW_PROCESS_GROUP is Windows-only *and* specific to
                    # signalling this long-lived child (CTRL_BREAK_EVENT on stop),
                    # so it stays here; the no-window half comes from the shared
                    # constant like every other spawn in the repo.
                    popen_kwargs["creationflags"] = (
                        subprocess.CREATE_NEW_PROCESS_GROUP | NO_WINDOW
                    )
                self._proc = subprocess.Popen(cmd, **popen_kwargs)
            except FileNotFoundError as exc:
                raise RuntimeError(f"❌ python launcher not found: {exc}") from exc
            except Exception as exc:
                raise RuntimeError(f"❌ failed to launch webapp: {exc}") from exc

            if wait:
                self._wait_until_ready()
            return self.status()

    def restart(self, wait: bool = True) -> WebappStatus:
        """Stop (if we own it) and start again. Used by the tray to pick up code changes."""
        status = self.status()
        if status.running and status.ownership == OWNERSHIP_EXTERNAL:
            raise RuntimeError(
                "Webapp is running but was started externally — cannot restart from here"
            )
        if status.running:
            self.stop()
        return self.start(wait=wait)

    def stop(self) -> WebappStatus:
        status = self.status()
        if status.ownership == OWNERSHIP_EXTERNAL:
            logger.info("✋ Leaving external webapp running (not ours)")
            return status
        if not status.running or self._proc is None:
            return status

        p = self._proc
        logger.info(f"🛑 Stopping webapp (pid={p.pid})")
        try:
            if sys.platform == "win32":
                try:
                    p.send_signal(signal.CTRL_BREAK_EVENT)
                except Exception as exc:
                    logger.debug(f"CTRL_BREAK_EVENT failed: {exc}")
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=3)
        finally:
            self._proc = None

        return WebappStatus(
            running=False,
            ownership=OWNERSHIP_NONE,
            pid=None,
            port=self.config.port,
            base_url=self.base_url,
            detail="stopped",
        )

    def _build_command(self, bind: Bind) -> List[str]:
        return [sys.executable, "-m", "app.webapp.serve", *serve_args(bind, self.config.server)]

    def _wait_until_ready(self) -> None:
        deadline = time.time() + self.config.startup_timeout_seconds
        while time.time() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                raise RuntimeError("❌ webapp uvicorn exited before becoming ready")
            if self.is_reachable():
                logger.info(f"✅ Webapp ready at {self.base_url}")
                return
            time.sleep(self.config.poll_interval_seconds)
        raise WebappStartupPending(
            f"webapp not ready within {self.config.startup_timeout_seconds}s "
            "(process still alive — may just be a slow boot)"
        )

    def watch_until_resolved(self) -> bool:
        """Keep polling a still-starting webapp until it's genuinely ready
        or genuinely dead — no second fixed timeout to guess at.

        Call after ``start(wait=True)`` raises :class:`WebappStartupPending`.
        Blocks the calling thread (run it off the UI/tray thread). Returns
        ``True`` once ``is_reachable()`` succeeds, ``False`` if the spawned
        process exits first without ever becoming reachable.
        """
        while True:
            if self._proc is None or self._proc.poll() is not None:
                return False
            if self.is_reachable():
                logger.info(f"✅ Webapp ready at {self.base_url}")
                return True
            time.sleep(self.config.poll_interval_seconds)

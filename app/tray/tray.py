"""System-tray launcher — owns the webapp lifecycle.

Mobile-first design means there's no real desktop UI to surface; the
tray exists so launching ``tray.bat`` brings the webapp up alongside
Windows login without keeping a console window open.

Menu:
    Open home automation       — open the local URL in the default browser
    Copy local URL             — clipboard the local URL (with ?token=…)
    Copy Tailscale URL         — clipboard https://<tailscale-host>:8447?token=…
    Restart webapp             — stop + start so a new pull is picked up
    Status                     — popup with webapp state
    --
    Quit                       — stop the webapp and exit
"""

from __future__ import annotations

# Standard library imports
import datetime
import json
import logging
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import List, Optional

from app.tray.single_instance import SingleInstance
from app.tray.watchdog import (
    DEFAULT_STARTUP_RETRY_DELAYS_S,
    BreadcrumbLog,
    retry_with_backoff,
)

# Local imports
from app.webapp.manager import (
    WebappManager,
    WebappStartupPending,
    load_config,
)
from src._tailscale_binary import tailscale_binary
from src.no_window import NO_WINDOW
from src.webapp_config import append_auth_token, load_webapp_config

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# The breadcrumb file is the ONLY durable record of tray-boot events under
# pythonw: `logging.basicConfig()`'s default
# stream handler writes into `sys.stderr`, which is `None` under `pythonw`, so
# every start/retry/failure line was previously discarded. Gitignored (*.log).
WATCHDOG_LOG = PROJECT_ROOT / "webapp" / "watchdog.log"
wd_log = BreadcrumbLog(WATCHDOG_LOG)

# Breadcrumbs for the Tailscale resolver. The tray runs under pythonw (no
# console), so logger output is void — a gitignored file log is the only way
# a future "Copy Tailscale URL" failure is diagnosable. webapp/*.log is
# already gitignored.
TS_DEBUG_LOG = PROJECT_ROOT / "webapp" / "tailscale_debug.log"


def _build_icon():
    """Lazy import Pillow so plain CLI use doesn't drag it in."""
    from PIL import Image
    # term-app-exempt: this app's fixed identifier
    tray_ico = PROJECT_ROOT / "assets" / "tray" / "home-automation.ico"
    if tray_ico.exists():
        return Image.open(tray_ico)
    icon_path = PROJECT_ROOT / "app" / "webapp" / "static" / "icons" / "icon-512.png"
    if icon_path.exists():
        return Image.open(icon_path)
    # Fallback: a tiny solid block.
    return Image.new("RGB", (32, 32), (74, 138, 243))


# `clip` copies a short string and exits at once; a hang means a wedged clipboard owner,
# and the caller is a tray menu handler that must not stall.
CLIPBOARD_TIMEOUT_S = 10


def _clipboard_copy(text: str) -> bool:
    """Best-effort Windows clipboard. Returns True on success."""
    if sys.platform == "win32":
        try:
            p = subprocess.run(
                ["clip"],
                input=text,
                text=True,
                check=False,
                encoding="utf-8",
                creationflags=NO_WINDOW,
                timeout=CLIPBOARD_TIMEOUT_S,
            )
            return p.returncode == 0
        except subprocess.TimeoutExpired:
            logger.warning("⚠️ clip did not finish within %ss; clipboard copy abandoned", CLIPBOARD_TIMEOUT_S)
        except OSError as exc:
            logger.debug(f"clip failed: {exc}")
    return False


def _ts_debug(msg: str) -> None:
    """Append a breadcrumb to the Tailscale debug log (best-effort)."""
    logger.debug(f"tailscale: {msg}")
    try:
        TS_DEBUG_LOG.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().isoformat(timespec="seconds")
        with TS_DEBUG_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {msg}\n")
    except OSError:
        pass


# The tailscale CLI answers from the local daemon at once; a hang means a wedged
# daemon, and the callers are tray menu handlers that must not stall.
TAILSCALE_TIMEOUT_S = 12


def _run_tailscale(binary: str, args: List[str]) -> subprocess.CompletedProcess:
    """Run the tailscale CLI windowless, with stdin detached.

    The shared ``NO_WINDOW`` flag stops a console flashing out of the
    windowless tray; ``stdin=DEVNULL`` avoids the invalid-handle trap a
    ``pythonw`` parent can hit when a child inherits a missing stdin.
    """
    return subprocess.run(
        [binary, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=TAILSCALE_TIMEOUT_S,
        check=False,
        creationflags=NO_WINDOW,
    )


def _tailscale_hostname() -> Optional[str]:
    """Return this machine's tailnet address, or None if unavailable.

    Prefers the full DNS name (e.g. ``host.tailnet.ts.net``) — the only
    form that resolves over MagicDNS from a phone, and the form the copied
    URL wants — and falls back to the raw ``100.x`` IP. The short hostname
    is deliberately NOT used: it doesn't resolve via MagicDNS off-LAN.
    Every failure path leaves a breadcrumb in ``webapp/tailscale_debug.log``
    since the windowless tray has no console.
    """
    binary = tailscale_binary()
    if binary is None:
        _ts_debug("CLI not found on PATH or under Program Files")
        return None
    _ts_debug(f"using binary {binary}")

    # 1. `status --json` → Self.DNSName (the FQDN).
    try:
        result = _run_tailscale(
            binary, ["status", "--self=true", "--peers=false", "--json"]
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _ts_debug(f"status raised {type(exc).__name__}: {exc}")
        result = None
    if result is not None:
        if result.returncode != 0:
            _ts_debug(
                f"status rc={result.returncode} "
                f"stderr={(result.stderr or '').strip()[:200]!r}"
            )
        else:
            try:
                data = json.loads(result.stdout)
                dns = ((data.get("Self") or {}).get("DNSName") or "").rstrip(".")
                if dns:
                    _ts_debug(f"resolved DNSName {dns}")
                    return dns
                _ts_debug(
                    f"status ok but DNSName empty; "
                    f"BackendState={data.get('BackendState')!r}"
                )
            except ValueError as exc:
                _ts_debug(f"status JSON parse failed: {exc}")

    # 2. Fallback: `tailscale ip -4` → the raw 100.x address.
    try:
        ip_res = _run_tailscale(binary, ["ip", "-4"])
        if ip_res.returncode == 0:
            lines = (ip_res.stdout or "").strip().splitlines()
            ip = lines[0].strip() if lines else ""
            if ip:
                _ts_debug(f"fell back to tailscale ip {ip}")
                return ip
        _ts_debug(
            f"ip -4 rc={ip_res.returncode} "
            f"stderr={(ip_res.stderr or '').strip()[:200]!r}"
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _ts_debug(f"ip -4 raised {type(exc).__name__}: {exc}")
    return None


def _tailscale_url(port: int, token: str, scheme: str) -> Optional[str]:
    """Token-bearing tailnet URL for this app, or None if no tailnet host.

    The ``.ts.net`` hostname is what the Tailscale (Let's Encrypt) cert is
    issued for, so opening this URL gives a valid, already-trusted cert on
    every device — including this PC — with **no** per-device trust step.
    Reaching the app over the tailnet interface is a non-loopback call, so the
    bearer token is appended (loopback would bypass the gate, the tailnet won't).
    """
    host = _tailscale_hostname()
    if not host:
        return None
    return append_auth_token(f"{scheme}://{host}:{port}", token)


def _notify(icon: Optional["pystray.Icon"], title: str, message: str) -> None:  # noqa: F821
    """Surface a tray message via the OS notification balloon, plus a log line.

    pythonw has no console, so the log line (always written) is the fallback
    trace and `icon.notify(...)` is what makes every startup/restart/status/
    copy-URL message visible in the real `pythonw.exe -m app.tray` launch
    path. `icon` may be
    ``None`` when this fires before the tray icon exists yet (the webapp-start
    notification can race the icon's own construction); the OS balloon is
    skipped then, but the log line still lands.
    """
    logger.info(f"🔔 {title}: {message}")
    if icon is not None:
        try:
            icon.notify(message, title)
        except Exception as exc:  # noqa: BLE001 — the OS balloon is best-effort
            logger.debug(f"tray notify failed: {exc}")


def _build_menu(manager: WebappManager, instance: SingleInstance, Menu, MenuItem):
    """The tray's right-click menu, each item bound to ``manager``."""

    def _open_app() -> None:
        """Open the dashboard, preferring the trusted tailnet URL.

        On this PC the Tailscale cert is issued for the ``.ts.net`` host, not
        loopback, so opening ``manager.base_url`` (127.0.0.1) would throw a
        cert-hostname-mismatch warning. The tailnet URL is valid everywhere and
        needs no certificate trust; fall back to the loopback URL only when no
        tailnet host resolves.
        """
        webapp_cfg = load_webapp_config()
        url = _tailscale_url(manager.config.port, webapp_cfg.auth_token, manager.scheme)
        webbrowser.open(url or manager.base_url)

    def copy_local(icon, item):  # noqa: ARG001
        webapp_cfg = load_webapp_config()
        url = append_auth_token(manager.base_url, webapp_cfg.auth_token)
        if _clipboard_copy(url):
            _notify(icon, "Copied local URL", url)
        else:
            _notify(icon, "Local URL", url)

    def copy_tailscale(icon, item):  # noqa: ARG001
        webapp_cfg = load_webapp_config()
        url = _tailscale_url(manager.config.port, webapp_cfg.auth_token, manager.scheme)
        if not url:
            _notify(
                icon,
                "Tailscale not available",
                "Couldn't resolve a tailnet hostname (is `tailscale` installed and logged in?).",
            )
            return
        if _clipboard_copy(url):
            _notify(icon, "Copied Tailscale URL", url)
        else:
            _notify(icon, "Tailscale URL", url)

    def restart_webapp(icon, item):  # noqa: ARG001
        def _do_restart():
            try:
                _notify(icon, "Home Automation", "Restarting webapp…")
                manager.restart(wait=True)
                _notify(icon, "Home Automation webapp restarted", manager.base_url)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"❌ webapp restart failed: {exc}")
                _notify(icon, "Restart failed", str(exc))

        threading.Thread(target=_do_restart, daemon=True).start()

    def show_status(icon, item):  # noqa: ARG001
        s = manager.status()
        _notify(icon, "Home Automation status", f"{s.detail} · {s.base_url}")

    def quit_app(icon, item):  # noqa: ARG001
        logger.info("👋 Tray quit requested")
        try:
            manager.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"⚠️  stop failed: {exc}")
        instance.release()
        icon.stop()

    def on_left_click(icon, item):  # noqa: ARG001
        _open_app()

    return Menu(
        MenuItem("🏠 Open home automation", on_left_click, default=True),
        MenuItem("📋 Copy local URL", copy_local),
        MenuItem("📋 Copy Tailscale URL", copy_tailscale),
        Menu.SEPARATOR,
        MenuItem("🔄 Restart webapp", restart_webapp),
        MenuItem("ℹ️ Status", show_status),
        Menu.SEPARATOR,
        MenuItem("🚪 Quit", quit_app),
    )


def _start_webapp_in_background(
    manager: WebappManager, icon: "pystray.Icon", starter_error: dict  # noqa: F821
) -> None:
    """Start the webapp on a daemon thread so the tray comes up at once.

    A start that exhausts every retry is recorded in ``starter_error["exc"]``,
    which makes the tray exit 1 on Quit.
    """
    # `WebappStartupPending` is not a failure — it means the process came up
    # but is still slow to answer — so it must never be treated as a
    # `retry_with_backoff` attempt failure (which would spawn a second
    # process on top of the still-booting one). `_attempt_start` swallows it
    # into `pending_exc` and returns normally, which reads as success to
    # `retry_with_backoff` and stops the retry loop right there.
    pending_exc: dict = {"exc": None}

    def _attempt_start() -> None:
        try:
            manager.start(wait=True)
        except WebappStartupPending as exc:
            pending_exc["exc"] = exc

    def _on_start_attempt_failed(attempt: int, exc: BaseException) -> None:
        wd_log(f"webapp start attempt {attempt} failed: {exc}")
        if attempt <= len(DEFAULT_STARTUP_RETRY_DELAYS_S):
            delay = DEFAULT_STARTUP_RETRY_DELAYS_S[attempt - 1]
            logger.warning(
                f"⚠️  webapp start attempt {attempt} failed, "
                f"retrying in {delay:.0f}s: {exc}"
            )

    def _keep_watching():
        if manager.watch_until_resolved():
            wd_log("webapp started")
            _notify(icon, "Home Automation webapp ready", manager.base_url)
        else:
            wd_log("webapp process exited before becoming ready")
            logger.error("❌ webapp process exited before becoming ready")
            _notify(
                icon,
                "Home Automation start failed",
                "webapp process exited before becoming ready",
            )

    def _start():
        try:
            retry_with_backoff(
                _attempt_start, DEFAULT_STARTUP_RETRY_DELAYS_S, _on_start_attempt_failed
            )
        except Exception as exc:  # noqa: BLE001 — every attempt was exhausted
            starter_error["exc"] = exc
            wd_log(f"webapp start FAILED permanently: {exc}")
            logger.error(f"❌ webapp start failed: {exc}")
            _notify(icon, "Home Automation start failed", str(exc))
            return

        exc = pending_exc["exc"]
        if exc is not None:
            # Process is still alive, just slow (a boot-storm cold start has
            # been observed taking ~20 minutes) — keep watching in the
            # background instead of reporting a permanent failure.
            wd_log(f"webapp startup pending: {exc}")
            logger.warning(f"⚠️  {exc} — still watching")
            _notify(
                icon,
                "Home Automation webapp starting…",
                "Taking longer than usual — still watching.",
            )
            threading.Thread(target=_keep_watching, daemon=True).start()
            return

        wd_log("webapp started")
        _notify(icon, "Home Automation webapp ready", manager.base_url)

    threading.Thread(target=_start, daemon=True).start()


def run_tray() -> int:
    """Run the tray icon. Returns when the user picks Quit."""
    try:
        import pystray  # type: ignore
        from pystray import Menu, MenuItem
    except ImportError as exc:
        logger.error(
            f"❌ pystray not installed ({exc}); install via `pip install -r requirements.txt`"
        )
        return 1

    # In-process single-instance guard guard: the tray.bat CIM
    # pre-check can let two near-simultaneous launches through, so the guarantee
    # must live in the process. Held for the tray's lifetime; the OS frees the
    # named mutex on exit. `instance` is intentionally kept referenced (quit).
    instance = SingleInstance(r"Global\home-automation-tray")  # term-app-exempt: this app's fixed identifier
    if not instance.acquired:
        logger.info("ℹ️  Another tray of this app is already running; exiting.")
        return 0

    manager = WebappManager(load_config())

    # Built (with its menu) before the background start thread, so `_start`
    # always has a live `icon` to notify through instead of racing
    # `icon.run()` — which only has to happen last, to block until Quit.
    icon = pystray.Icon(
        "home-automation",  # term-app-exempt: this app's fixed identifier
        icon=_build_icon(),
        title="Home Automation",
        menu=_build_menu(manager, instance, Menu, MenuItem),
    )

    starter_error: dict = {"exc": None}
    _start_webapp_in_background(manager, icon, starter_error)

    icon.run()
    if starter_error["exc"] is not None:
        return 1
    return 0

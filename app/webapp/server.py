r"""FastAPI webapp — mobile-first MELCloud Home control dashboard.

Routes are split across ``app/webapp/routers/`` — one module per mount,
listed below in the same order they're mounted in ``create_app()``. Each
module's own docstring documents its exact endpoints; kept as one line per
module here (not a per-endpoint table) so this list can't drift out of sync
with the router set, as an exhaustive per-endpoint table would.

    misc               → /, /healthz, /api/version
    (static mount)     → /static/*                        (StaticFiles, mounted in create_app — not a router)
    auth               → /api/login, /api/remote-access   (sign-in; Settings: can other devices open the app)
    units              → /api/units*                    (MELCloud Home units)
    hvac presets       → /api/hvac/presets*             (save, load, export AC presets)
    hvac day plan      → /api/hvac/day-plan             (one day of a preset per room, read-only)
    energy             → /api/energy*                   (solar flow/history/cost/forecast)
    circuits           → /api/circuits*                  (Athom CT-clamp per-circuit power)
    weather            → /api/weather
    tuya               → /api/tuya*                      (Smart Life / Tuya plugs, blinds)
    blind_schedules    → /api/blinds/schedules, /api/blinds/alarm-pairing
    blind_timing       → /api/blinds/timing*, /api/tuya/{id}/preset
    ups                → /api/ups*                        (USB UPS + notify prefs)
    tesla              → /api/tesla*                      (read-only car card, history, sessions; its settings at /api/settings/tesla)
    energy_savings     → /api/energy/solar-savings, /api/settings/solar-savings (solar and heat pump, and its inputs)
    savings            → /api/tesla/savings, /api/settings/ev-savings (the EV against the previous car, and its inputs)
    charger            → /api/charger*                    (V2C home charger: live reading, start/pause, current, dynamic mode)
    trail              → /api/trail/owntracks             (phone locations for the car's trip trail; tailnet only, per-phone sign-in)
    lights             → /api/lights*                     (Elgato lights)
    cameras            → /api/cameras*                    (RTSP/ONVIF, snapshot, stream, PTZ, presets)
    security           → /api/security, /api/security/events, /api/security/{action}, zones
    security_schedules → /api/security/schedules
    security_scene     → /api/security/scene-pairings
    security_override  → /api/security/overrides
    security password  → /api/security/password       (Settings Password row, vendored)
    security_notify    → /api/security/notify-prefs
    network            → /api/network*                    (LAN health, AP/router reboot, device/wifi hide, wifi rename)
    dhcp_plan          → /api/network/dhcp-plan, /dhcp-overrides*, /dhcp-reservations/apply
    presence           → /api/presence*, /api/location*                (webhook/CRUD state + iCloud diagnostics)
    presence_locate    → /api/presence/locate, /api/presence/eta        (locate/ETA voice bridge)
    presence_trust     → /api/presence/icloud/{account}/trust/*         (iCloud browser-trust renewal)
    push               → /api/push*                       (browser Web Push)
    hyperv             → /api/hyperv*                      (Home Assistant VM status/start/stop)
    searxng            → /api/searxng*                      (Tier-3 voice search backend status/start)
    ha                 → /api/ha*                          (Voice PE rooms, push-to-talk, transcribe proxy)
    activity           → /api/activity*, /api/measurements/freshness   (unified event log; are the samples still saved)
    nav_debug          → /api/nav-debug                    (client nav-pin diagnostics)
    wake_alarms        → /api/wake-alarms*, /api/wake-timers*
    reminders          → /api/reminders*                    (bidirectional voice/app reminders)
    calendar_events    → /api/calendar/voice                 (voice-only Google Calendar event creation)
    google connection  → /api/google/connection              (Settings status row, vendored)
    voice_commands     → /api/voice-commands                 (read-only voice cheat-sheet catalogue)
    web_search         → /api/voice/search                   (Spanish voice web search: SearXNG es + hub summary)
    pc_fleet           → /api/pc-fleet*                     (UPS-triggered fleet-shutdown prefs + hub proxy)
    actions            → /api/actions/{action_id}           (generalized action alias)
    scenes             → /api/scenes*                     (list and run home scenes)
    usage_log          → /api/usage/events, /api/usage/summary  (vendored local-only view/tap log)
    data_structure     → /api/schema                      (the SQLite databases' tables and links, structure only)

Run with::

    & .\.venv\Scripts\python.exe -m uvicorn app.webapp.server:app --host 0.0.0.0 --port 8447
    .\scripts\webapp.bat                                      # HTTPS when cert present
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import logging.handlers
import math
import mimetypes
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, List

import aiohttp
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

from app.webapp import read_snapshot
from app.webapp.actions_registry import warn_unconfigured_quick_actions
from app.webapp.automation import start_automation
from app.webapp.bind import started_state
from app.webapp.blind_schedules import start_blind_schedules
from app.webapp.charger_sampler import start_charger_sampler
from app.webapp.contracted_power_monitor import start_contracted_power_monitor
from app.webapp.ha_trace_collector import start_ha_trace_collector
from app.webapp.middleware import (
    BearerTokenMiddleware,
    SecurityHeadersMiddleware,
    require_authenticated,
)
from app.webapp.observability import SlowRequestLogMiddleware, ensure_slow_log_handler
from app.webapp.power_monitor import start_power_monitor
from app.webapp.presence_automation import start_presence_automation
from app.webapp.presence_ha_refresher import start_presence_ha_refresher
from app.webapp.presence_refresher import start_presence_refresher
from app.webapp.process_stats import start_process_stats
from app.webapp.routers import misc
from app.webapp.routers._helpers import BUILD_INFO, JS_BUNDLE, LONG_CACHE, STATIC_DIR
from app.webapp.routers.car import charger, savings, trail
from app.webapp.routers.energy import (
    circuits,
    contracted_power,
    energy,
    solar_ceiling,
    tesla,
    ups,
    weather,
)
from app.webapp.routers.energy import (
    savings as energy_savings,
)
from app.webapp.routers.home import (
    blind_schedules,
    blind_timing,
    calendar_events,
    ha,
    hyperv,
    lights,
    pc_fleet,
    reminders,
    scenes,
    searxng,
    tuya,
    units,
    voice_commands,
    wake_alarms,
    web_search,
)
from app.webapp.routers.hvac import day_plan as hvac_day_plan
from app.webapp.routers.hvac import presets as hvac_presets
from app.webapp.routers.network import dhcp_plan, network
from app.webapp.routers.presence import presence, presence_locate, presence_trust
from app.webapp.routers.security import (
    cameras,
    security,
    security_notify,
    security_override,
    security_scene,
    security_schedules,
)
from app.webapp.routers.system import (
    actions,
    activity,
    auth,
    data_structure,
    nav_debug,
    push,
)
from app.webapp.sampler import start_sampler
from app.webapp.searxng_watchdog import start_searxng_watchdog
from app.webapp.security_automation import start_security_schedules
from app.webapp.speedtest_schedule import start_nightly_speedtest
from app.webapp.telemetry_sampler import start_telemetry_sampler
from app.webapp.tesla_sampler import start_tesla_sampler
from app.webapp.tuya_address_monitor import start_tuya_address_monitor
from app.webapp.wake_alarm_automation import start_wake_alarms
from src import remote_bind, telemetry
from src.automation_owner import AutomationOwnership, automation_engines_opt_in
from src.compression import StreamSafeGZipMiddleware
from src.data_structure import usage_db_path
from src.devices.cameras.camera_token import verify as _verify_camera_token
from src.google_connection_routes import GoogleConnection, google_connection_router
from src.presence import calendar_write
from src.push_notifications import validate_push_config
from src.request_timing import RequestTimingMiddleware, default_executor
from src.runtime_data import runtime_data_dir
from src.runtime_files import log_path
from src.security_routes import security_router
from src.self_restart import RestartTarget, restart_router
from src.usage_log import usage_router
from src.webapp_config import load_webapp_config

logger = logging.getLogger(__name__)

# Hash-stamped assets get a one-year immutable cache: the fleet hash in
# the query string makes the URL change on every edit, so a stale copy
# can never be served. Icons + manifest revalidate daily — they almost
# never change but we don't want a year of staleness either.
_DAY_CACHE = "public, max-age=86400"
_IMMUTABLE_SUFFIXES = frozenset({".js", ".css"})
_DAILY_SUFFIXES = frozenset({".webmanifest", ".png", ".ico"})


# static-mount-exempt: this repo's own static mount; moving it to static_mount.py is its own change
class CachingStaticFiles(StaticFiles):
    """``StaticFiles`` with per-file ``Cache-Control`` + JS-import stamping.

    Starlette's mount serves every file with only ``ETag`` /
    ``Last-Modified``, leaving iOS Safari free to heuristic-cache the
    module graph and the PWA shell. This subclass stamps an explicit
    policy keyed on the suffix, and rewrites each served ``.js`` module's
    relative ``import`` URLs to carry the build fleet hash — so an edit to
    any module busts the whole graph.
    """

    def file_response(
        self,
        full_path: "os.PathLike[str]",
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        path = Path(full_path)
        suffix = path.suffix.lower()

        if suffix == ".js":
            try:
                body = path.read_text(encoding="utf-8")
            except OSError:
                return super().file_response(
                    full_path, stat_result, scope, status_code
                )
            media_type, _ = mimetypes.guess_type(str(path))
            return Response(
                content=BUILD_INFO.stamp_js(body, path),
                status_code=status_code,
                media_type=media_type or "text/javascript",
                headers={"Cache-Control": LONG_CACHE},
            )

        response = super().file_response(
            full_path, stat_result, scope, status_code
        )
        if suffix in _IMMUTABLE_SUFFIXES:
            response.headers["Cache-Control"] = LONG_CACHE
        elif suffix in _DAILY_SUFFIXES:
            response.headers["Cache-Control"] = _DAY_CACHE
        return response


# The restart sheet's recipe. `cmd /c` does not search the working directory when
# NoDefaultCurrentDirectoryInExePath is set (it is, on the fleet host), so the
# batch file is path-qualified.
RESTART_COMMAND = ("cmd.exe", "/c", ".\\tray.bat", "--restart")


# Persistent log sink for the webapp process. The tray launches
# uvicorn with stdout/stderr → DEVNULL, so without a file handler every INFO/
# WARNING breadcrumb the app emits is discarded — exactly the lines needed to
# diagnose e.g. a MAC→IP resolve failing only in the tray-launched process.
# Attached to the ROOT logger so it captures every module regardless of how
# the webapp was launched (tray, webapp.bat, bare uvicorn). Rotating so it can
# never grow unbounded; webapp/*.log is gitignored.
_WEBAPP_LOG_PATH = log_path("webapp.log")


def ensure_webapp_log_handler() -> None:
    """Attach the rotating ``webapp/webapp.log`` file handler to root, once."""
    root = logging.getLogger()
    if any(
        isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename).resolve() == _WEBAPP_LOG_PATH.resolve()
        for h in root.handlers
    ):
        return
    try:
        _WEBAPP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            _WEBAPP_LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setLevel(logging.INFO)
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root.addHandler(fh)
        # Root defaults to WARNING; drop to INFO so the breadcrumb lines
        # actually reach the file. Uvicorn's own loggers keep their handlers
        # and don't propagate, so this does not duplicate access logs.
        if root.level in (logging.NOTSET, logging.WARNING):
            root.setLevel(logging.INFO)
    except OSError as exc:
        logger.warning("⚠️  Could not open %s: %s", _WEBAPP_LOG_PATH, exc)


async def _cancel_all(tasks: list[asyncio.Task]) -> None:
    """Cancel every task, then wait for each to finish."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _start_engines() -> List["asyncio.Task"]:
    """Start every automation loop; one that is switched off returns no task."""
    started = (
        start_sampler(),
        start_telemetry_sampler(),
        start_tesla_sampler(),
        start_charger_sampler(),
        start_automation(),
        start_presence_refresher(),
        start_presence_ha_refresher(),
        start_presence_automation(),
        start_security_schedules(),
        start_blind_schedules(),
        start_wake_alarms(),
        start_power_monitor(),
        start_contracted_power_monitor(),
        start_ha_trace_collector(),
        start_searxng_watchdog(),
        start_nightly_speedtest(),
        start_tuya_address_monitor(),
    )
    return [task for task in started if task is not None]


def _hardware_snapshots() -> list:
    """The LAN reads the owner fills at boot, so no first page open waits on them."""
    return [
        energy.ENERGY_SNAPSHOT,
        circuits.CIRCUITS_SNAPSHOT,
        lights.LIGHTS_SNAPSHOT,
        tuya.TUYA_SNAPSHOT,
        cameras.CAMERAS_SNAPSHOT,
    ]


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own background tasks for the process life."""
    # A background thread: start-up never waits on the first (cold) esbuild run.
    JS_BUNDLE.start()
    # Initialize the unified telemetry store first, so producers (alarm/power/
    # presence/plug/RISCO) mirror their events into it from the first request.
    # Done in lifespan (not create_app) so importing the app for tests
    # never touches the real DB; the API test layer points it at a temp DB.
    try:
        telemetry.init_db()
    except Exception as exc:  # noqa: BLE001 — telemetry is non-critical to serving
        logger.warning("⚠️  Telemetry store init failed (events disabled): %s", exc)

    # Validate the VAPID private key once at boot rather than discovering it's
    # unreadable on the first presence/power/alarm push — logs its own
    # clear warning and is non-critical to serving either way.
    try:
        validate_push_config()
    except Exception as exc:  # noqa: BLE001 — push validation is non-critical to serving
        logger.warning("⚠️  Web Push config validation failed: %s", exc)

    # Surface unbound Stream Deck plug/AC actions at boot instead of on the
    # first button press — logs its own warning, non-critical to serving.
    try:
        warn_unconfigured_quick_actions()
    except Exception as exc:  # noqa: BLE001 — a config check must never block boot
        logger.warning("⚠️  Quick-action config check failed: %s", exc)

    # What still lands on the default pool (a library's DNS lookup) is timed like src.pools.
    asyncio.get_running_loop().set_default_executor(default_executor())
    # One shared outbound pool for request-driven HA + Voice Transcriber calls.
    # In particular, live dictation sends a chunk every second; reusing this
    # pool avoids constructing a new client/socket pool for every chunk.
    app.state.outbound_http = aiohttp.ClientSession()

    # The write-side automation loops act on the real alarm, AC units, blinds
    # and household notifications, so they run only where the launcher opted
    # in (a throwaway worktree instance would re-fire the alarm schedule) and,
    # there, only in the one process holding the ownership lock. Every
    # other instance still serves the API/PWA, with none of these loops.
    engines_on, engines_why = automation_engines_opt_in()
    ownership = AutomationOwnership(port=app.state.webapp_config.port) if engines_on else None
    app.state.automation_owned = bool(ownership and ownership.held)
    if ownership is None:
        logger.info(
            "ℹ️  automation engines off — %s; serving the API/PWA only",
            engines_why,
        )
        tasks = []
    elif ownership.held:
        logger.info(
            "ℹ️  automation ownership acquired (pid=%s, %s) — write-side loops enabled",
            os.getpid(), engines_why,
        )
        tasks = _start_engines()
    else:
        logger.warning(
            "⚠️  automation ownership held by another process (%s) — serving read-only, no write-side loops",
            ownership.owner_info or "info unavailable",
        )
        tasks = []
    # Read-side, so every instance runs them; each fetches only while read.
    tasks.extend(asyncio.create_task(s.tick_forever()) for s in read_snapshot.registered())
    # Read-only, so any instance: the thread/handle/rss line that makes a slow leak visible.
    process_stats = start_process_stats()
    if process_stats is not None:
        tasks.append(process_stats)
    # The owner only: the Modbus dongle and the plugs take few clients at a
    # time, and a throwaway instance must not sweep the LAN just by booting.
    if app.state.automation_owned:
        tasks.extend(asyncio.create_task(s.warm()) for s in _hardware_snapshots())
    # Any instance: a plain HTTPS read, so the first tile load after a restart
    # doesn't pay for a cold TLS handshake inside the request.
    tasks.append(asyncio.create_task(weather.WEATHER_SNAPSHOT.warm()))
    try:
        yield
    finally:
        await _cancel_all(tasks)
        if ownership is not None:
            ownership.release()
        await app.state.outbound_http.close()


def _include_vendored_routers(app: FastAPI) -> None:
    """Mount the vendored routers that follow this app's own."""
    # The Settings "Google" row. Opening Settings probes Google once, read-only.
    app.include_router(google_connection_router(
        [GoogleConnection(
            id="calendar",
            label="Google Calendar",
            token_path=calendar_write.TOKEN_PATH,
            scopes=calendar_write.SCOPES,
            consent_command=calendar_write.CONSENT_COMMAND,
        )],
        guard=require_authenticated,
    ))
    # Which views and controls get used, and on which device class, so a design
    # review reads frequencies instead of asking.
    # Local SQLite only, behind BearerTokenMiddleware like every /api route.
    app.include_router(usage_router(usage_db_path()))

    # The build readout's restart sheet: runs this repo's own `tray.bat --restart`.
    # Same bearer gate as every other /api write; loopback bypasses it like the rest.
    app.include_router(restart_router(
        targets=[RestartTarget("app", "Restart app", RESTART_COMMAND)],
        # The startup toast restarts only this declared recipe, never one the page names.
        startup_target="app",
        # term-app-exempt: this app's fixed identifier
        status_dir=runtime_data_dir("home-automation") / "restart",
        guard=require_authenticated,
    ))


def create_app() -> FastAPI:
    """Build the FastAPI app, wired with config + auth + routers."""
    webapp_cfg = load_webapp_config()
    ensure_webapp_log_handler()
    auth.ensure_auth_log_handler()
    ensure_slow_log_handler()

    app = FastAPI(title="Home Automation", version="0.1.0", lifespan=lifespan)

    # Read the token from app.state on every request so a future rotate
    # could take effect without re-importing the module.
    app.add_middleware(
        BearerTokenMiddleware,
        get_token=lambda: getattr(app.state.webapp_config, "auth_token", ""),
        verify_camera_token=lambda tok: _verify_camera_token(
            tok, getattr(app.state.webapp_config, "auth_token", "")
        ),
    )

    # Just outside the auth gate, so a sign-in refusal carries the headers too.
    app.add_middleware(SecurityHeadersMiddleware)

    # Splits each API answer's thread time into queueing and work per pool
    # (Server-Timing) and warns on a pile-up of requests in flight. The slow
    # lines stay with SlowRequestLogMiddleware, which skips streams.
    app.add_middleware(RequestTimingMiddleware, slow_s=math.inf)
    # Times the request through auth and the routes; compression sits outside it.
    app.add_middleware(SlowRequestLogMiddleware)
    # Added last, so outermost: an auth failure or a bodyless response passes
    # through it unchanged. The camera stream and snapshot are skipped by
    # content type (multipart/x-mixed-replace, image/jpeg), so no bypass path.
    app.add_middleware(StreamSafeGZipMiddleware, bypass_paths=())

    app.state.webapp_config = webapp_cfg
    app.state.login_lockout = auth.build_login_lockout()

    # Before the /static mount, which would otherwise answer this prefix itself.
    app.include_router(misc.bundle_router)
    if STATIC_DIR.exists():
        app.mount(
            "/static",
            CachingStaticFiles(directory=str(STATIC_DIR)),
            name="static",
        )

    # The Settings Password row. Every sign-in reads the stored hash and nothing
    # password-dependent is fixed at start, so a new one needs no restart. Mounted
    # before the alarm routes, whose `/api/security/{action}` would take the POST.
    app.include_router(security_router(
        guard=require_authenticated,
        # With no password the app started on loopback; only a restart opens it to the phone.
        restart_needed=lambda: started_state() == remote_bind.STATE_NO_PASSWORD,
        legacy=lambda: app.state.webapp_config.auth_password,
        # Sign-in from another device also needs the access token; the first password save creates it.
        read_access_token=lambda: app.state.webapp_config.auth_token,
        store_access_token=lambda token: auth.store_access_token(app, token),
    ))
    # Registration order is the match order for overlapping paths.
    for module in (
        misc, auth, units, hvac_presets, hvac_day_plan, contracted_power, energy, energy_savings, solar_ceiling, circuits, weather, tuya, blind_schedules, blind_timing, ups, tesla, savings, charger, trail,
        lights, cameras, security, security_schedules, security_scene,
        security_override, security_notify, network, dhcp_plan, presence,
        presence_locate, presence_trust, push, hyperv, searxng, ha, activity, nav_debug,
        wake_alarms, reminders, calendar_events, voice_commands, web_search, pc_fleet,
        actions, scenes, data_structure,
    ):
        app.include_router(module.router)
    app.include_router(tesla.settings_router)
    _include_vendored_routers(app)

    logger.info(
        "ℹ️  webapp build %s (fleet %s) built %s",
        BUILD_INFO.git_sha,
        BUILD_INFO.fleet_hash or "missing",
        BUILD_INFO.built_at,
    )
    logger.info(
        "ℹ️  webapp ready (auth gate %s)",
        "ON" if webapp_cfg.auth_token else "OFF",
    )
    return app


# Module-level app for `uvicorn app.webapp.server:app`.
app = create_app()

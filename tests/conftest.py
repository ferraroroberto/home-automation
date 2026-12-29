"""Suite-wide fixtures.

Keeps a test run off everything live: the checkout's files, the devices, and the
network beyond this machine. The activity stores need the most care.
Producers mirror events into `src.telemetry` (#289), and the mirror is gated on
a process-global `default_db_ready` flag that the API-test layer flips on.
Without isolation, once that flag is set any later test's `append_activity`
(alarm / power / presence unit tests) mirrors fake events into the live
`webapp/telemetry.sqlite3` — the pollution bug fixed in #296. Pointing
`DEFAULT_DB_PATH` at a per-test temp DB for the whole tree closes it regardless
of flag state or test order. The same goes for the JSONL side of
`append_activity`: without redirecting `LOGS_DIR`, an endpoint that logs
activity (e.g. `/api/presence/locate`, #442) appends test fixtures into the
real `logs/*.jsonl` trail.
"""

from __future__ import annotations

import os
import socket
import struct
import sys
import tempfile
from pathlib import Path

import pytest

from tests.e2e._isolation import watch_off_host, watch_writes


def _socketpair_without_time_wait(*args, _pair=socket.socketpair, **kwargs):
    ends = _pair(*args, **kwargs)
    for end in ends:
        end.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("HH", 1, 0))
    return ends


# Windows builds each event loop's self-pipe from a loopback socket pair, and a
# normal close holds its port in TIME_WAIT for minutes. The suite opens
# thousands of loops on a box shared with the live apps, so the pair closes with
# a reset instead: it only ever carries wake-up bytes.
if sys.platform == "win32":
    socket.socketpair = _socketpair_without_time_wait

# No test of either suite may change the checkout's live files (.env, devices.json,
# a non-sample file under config/): a test run on the primary checkout would
# rewrite what the live app is using. Installed at import, so collection counts.
_LIVE_WRITES = watch_writes()

# Nor may a test reach a router, camera, plug or cloud: a read that is not faked
# is refused, and the test that tried it fails.
_OFF_HOST = watch_off_host()

# The usage-log router (#906) binds its SQLite path when `app.webapp.server`
# builds the app at import, before any fixture runs, so the redirect has to be
# in the environment before the first test module imports the server. One
# throwaway file per run; the suite never reads the real usage.sqlite3.
USAGE_TEST_DB = Path(tempfile.mkdtemp(prefix="ha_usage_")) / "usage.sqlite3"
os.environ["USAGE_LOG_DB_PATH"] = str(USAGE_TEST_DB)

# The login password hash (src/password.py) is read on every login, so a run
# must never see the live config/app_password.json: point it at a file that
# does not exist. Assigned, not defaulted, so no outer value reaches the live
# file; servers the suite spawns inherit it.
# term-app-exempt: this app's fixed identifier
os.environ["APP_PASSWORD_FILE"] = str(Path(tempfile.mkdtemp(prefix="home-automation-password-")) / "app_password.json")


# The restart record (src/self_restart.py) lives under this app's runtime-data
# directory; a run must never read or write the real one.
# term-app-exempt: this app's fixed identifier
os.environ["HOME_AUTOMATION_DATA_DIR"] = tempfile.mkdtemp(prefix="home-automation-data-")

# `create_app()` attaches the app's log files at import; without this a run
# writes fixture lines into the live logs and rotates real history out. Servers
# the suite spawns inherit it.
os.environ["HOME_AUTOMATION_LOG_DIR"] = tempfile.mkdtemp(prefix="ha_logs_")

# Every device write (blinds, plugs, alarm, HVAC, lights, cameras, router) raises
# under this flag (src/devices/actuation_guard.py), so a test that forgets to fake a
# device fails loudly instead of moving the real one. Assigned at import, before
# any test or spawned server runs; the e2e boot inherits it.
os.environ["HOME_AUTOMATION_NO_ACTUATE"] = "1"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "windows_only: needs a Windows-only API; the Mac nightly's unit leg deselects it "
        "(.fleet.toml [windows_only_ratchet] fails an unmarked one)",
    )


@pytest.fixture(autouse=True)
def _no_live_file_writes():
    """Fail the test that changed a live file (what a test runs in a child process is not seen)."""
    yield
    changed = sorted(set(_LIVE_WRITES))
    _LIVE_WRITES.clear()
    assert not changed, f"this test changed the checkout's live files, point the store at tmp_path: {changed}"


@pytest.fixture(autouse=True)
def off_host_attempts():
    """Fail the test that tried to leave this machine, even if the code under test caught it."""
    yield _OFF_HOST
    refused = sorted(set(_OFF_HOST))
    _OFF_HOST.clear()
    assert not refused, f"this test tried to leave the machine, fake that read: {refused}"


@pytest.fixture(autouse=True)
def _isolate_activity_stores(tmp_path, monkeypatch) -> None:
    """Point telemetry + JSONL activity logs at per-test temp paths."""
    import src.activity_log as activity_log
    import src.telemetry as tel

    monkeypatch.setattr(tel, "DEFAULT_DB_PATH", tmp_path / "telemetry.sqlite3")
    tel.init_db()
    monkeypatch.setattr(activity_log, "LOGS_DIR", tmp_path / "logs")


@pytest.fixture(autouse=True)
def _isolate_device_files(tmp_path, monkeypatch) -> None:
    """Point the Tuya device file and the blind stores at temp paths.

    The real ``devices.json`` holds the LAN keys a write needs, and the real blind
    stores decide whether a disarm opens the blinds, so no test may read them. A
    test that needs a device file or a blind store still sets its own.
    """
    import src.devices.tuya.blind_automation as blind_automation
    import src.devices.tuya.blind_position as blind_position
    import src.devices.tuya.blind_timing as blind_timing
    import src.devices.tuya.tuya_client as tuya_client

    monkeypatch.setattr(tuya_client, "_DEVICE_FILE", tmp_path / "devices.json")
    monkeypatch.setattr(blind_automation, "SCHEDULES_PATH", tmp_path / "blind_schedules.json")
    monkeypatch.setattr(blind_automation, "ALARM_PREFS_PATH", tmp_path / "blind_alarm.json")
    monkeypatch.setattr(blind_timing, "TIMING_PATH", tmp_path / "blind_timing.json")
    monkeypatch.setattr(blind_position, "POSITIONS_PATH", tmp_path / "blind_positions.json")
    # Pending timed Stops, and the positions read from the store, are process memory.
    blind_position.presets.reset()


@pytest.fixture(autouse=True)
def _isolate_tesla_settings(tmp_path, monkeypatch) -> None:
    """Start every test with no saved Tesla settings and no counted request.

    The ``.env`` fallback is off too: the checkout's own values are the owner's.
    """
    import src.devices.car.ev_savings_settings as ev_savings_settings
    import src.devices.car.tesla_auth as tesla_auth
    import src.devices.car.tesla_budget as tesla_budget
    import src.devices.car.tesla_settings as tesla_settings

    monkeypatch.setattr(tesla_auth, "DEFAULT_TOKENS_PATH", tmp_path / "tesla_tokens.json")
    monkeypatch.delenv("TESLA_TOKENS_PATH", raising=False)
    monkeypatch.setattr(tesla_settings, "DEFAULT_PATH", tmp_path / "tesla_settings.json")
    monkeypatch.setattr(ev_savings_settings, "DEFAULT_PATH", tmp_path / "ev_savings.json")
    for module in (tesla_auth, tesla_settings):
        monkeypatch.setattr(module, "load_dotenv", lambda **_kw: None)
    monkeypatch.setattr(tesla_budget, "DEFAULT_DB_PATH", tmp_path / "tesla_requests.sqlite3")
    for name in ("SAMPLER_ENABLED", "ACTIVE_INTERVAL_S", "IDLE_INTERVAL_S", "USABLE_KWH", "HOME_RADIUS_M"):
        monkeypatch.delenv(f"TESLA_{name}", raising=False)


@pytest.fixture(autouse=True)
def _no_live_charger(monkeypatch) -> None:
    """No test reads the owner's charger: none is set up, and no address is remembered."""
    import src.devices.car.charger_client as charger_client

    monkeypatch.setattr(charger_client, "load_dotenv", lambda **_kw: None)
    monkeypatch.delenv("V2C_CHARGER_MAC", raising=False)
    charger_client.reset_state()


@pytest.fixture(autouse=True)
def _isolate_presence_state(tmp_path, monkeypatch) -> None:
    """Point the presence state file at a temp path.

    Engines that fire an alarm action record it there, so any test that runs one
    would otherwise rewrite the live app's presence state.
    """
    import src.presence.presence_engine as presence_engine

    monkeypatch.setattr(presence_engine, "STATE_PATH", tmp_path / "presence_state.json")


@pytest.fixture(autouse=True)
def _isolate_watch_trackers(tmp_path, monkeypatch) -> None:
    """Start every test with no watch configured and an empty watch cache.

    The checkout's ``config/`` can name a real watch, which a test would then
    list, or read from the owner's Home Assistant.
    """
    import app.webapp.presence_ha_refresher as ha_refresher
    import src.presence.ha_watch as ha_watch

    monkeypatch.setattr(ha_watch, "TRACKERS_PATH", tmp_path / "presence_ha_trackers.json")
    monkeypatch.setattr(ha_refresher, "_CACHE", ha_refresher.HaWatchCache())


@pytest.fixture(autouse=True)
def _no_live_google(monkeypatch) -> None:
    """No test may load a Google library through ``src.google_oauth``.

    The checkout's ``config/`` can hold a real calendar token, and every real
    refresh, service and consent starts by importing one of those libraries. A
    test with fakes passes its own loader and builder, so it never gets here.
    """
    import src.google_oauth.errors as google_errors

    def _refuse(name: str):
        raise ImportError(f"{name}: no live Google in tests")

    monkeypatch.setattr(google_errors, "import_module", _refuse)


@pytest.fixture
def device_writes_allowed(monkeypatch) -> None:
    """Lift the device-write guard for a test that fakes the device or session layer itself.

    Only for a test that hands the write a fake device, session or client, so
    nothing real is reachable even with the guard down.
    """
    monkeypatch.delenv("HOME_AUTOMATION_NO_ACTUATE", raising=False)


@pytest.fixture(autouse=True)
def _fresh_read_snapshots() -> None:
    """Start every test with empty read snapshots.

    They are module state, and loops outside the routers (the presence and
    power monitors) read through them too, so a value cached by one test's
    fake fetcher would otherwise answer the next test's read. A snapshot not
    yet registered starts empty when its router is imported.
    """
    from app.webapp import read_snapshot

    for snap in read_snapshot.registered():
        snap.reset()

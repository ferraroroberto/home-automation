"""The autobooted webapp must see none of the checkout's live configuration.

Every ``GET`` the browser suite leaves unstubbed is served by the disposable
instance; on the checkout's own ``config/`` and ``.env`` it would query real
devices and accounts. The harness's teardown fails a run that touched a live
file; these tests hold the environment, the watcher and every store's default
path without a browser, so they run in the gate whatever the diff routes to.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from src.no_window import NO_WINDOW
from src.runtime_files import CONFIG_DIR_ENV
from tests.e2e._isolation import (
    checkout_env_names,
    is_live_file,
    read_breaches,
    watch_off_host,
)
from tests.e2e.conftest import _REPO_ROOT, _autoboot_env

# Imports every app module under the harness's environment and reports each
# module-level path still naming a live file.
_LIVE_PATHS_SNIPPET = """
import importlib, json, pkgutil, sys
from pathlib import Path
import app.webapp, src
from tests.e2e._isolation import is_live_file

for package in (src, app.webapp):
    for found in pkgutil.walk_packages(package.__path__, package.__name__ + "."):
        # A __main__ is a command, not a module: importing it runs the command
        # (the vendored google_oauth one is the consent) and holds no path.
        if not found.name.endswith(".__main__"):
            importlib.import_module(found.name)

# The vendored src.password keeps its checkout default and resolves the
# override per call, so what it resolves to is checked, not the constant.
from src.password import password_file
live = ["src.password.password_file()"] if is_live_file(str(password_file())) else []
exempt = {"src.password.DEFAULT_PATH", "src.automation_owner.DOTENV_PATH"}
for name, module in list(sys.modules.items()):
    if name.split(".")[0] not in ("src", "app"):
        continue
    for attribute, value in vars(module).items():
        # DOTENV_PATH is read only once the engines are opted in, never here.
        if f"{name}.{attribute}" not in exempt and isinstance(value, Path) and is_live_file(str(value)):
            live.append(f"{name}.{attribute}")
print(json.dumps(sorted(live)))
"""

_WATCH_SNIPPET = """
import sys
from pathlib import Path
from tests.e2e._isolation import watch

root, report = Path(sys.argv[1]), Path(sys.argv[2])
watch(report, root)
(root / "config" / "tariff.sample.json").read_text()
(root / ".env").read_text()
(root / "config" / "new.json").write_text("{}")
"""


_WATCH_WRITES_SNIPPET = """
import json, os, sys
from pathlib import Path
from tests.e2e._isolation import watch_writes

root = Path(sys.argv[1])
changes = watch_writes(root)
(root / ".env").read_text()
(root / "config" / "state.json").read_text()
(root / "config" / "new.json").write_text("{}")
os.replace(root / "config" / "new.json", root / "config" / "state.json")
print(json.dumps([c.replace(os.sep, "/") for c in changes]))
"""


def _run(code: str, env: dict, *args: str) -> str:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=str(_REPO_ROOT), env=env, capture_output=True, text=True, check=True,
        timeout=120, creationflags=NO_WINDOW,
    ).stdout


def test_autoboot_env_hands_over_no_credential_and_no_live_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MELCLOUD_PASSWORD", "inherited")
    monkeypatch.setenv("RISCO_PIN", "inherited")

    env = _autoboot_env(tmp_path)

    config_dir = Path(env[CONFIG_DIR_ENV])
    assert config_dir.parent == tmp_path
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    assert env["HOME_AUTOMATION_NO_ACTUATE"] == "1"
    leaked = [n for n in checkout_env_names() if env.get(n) == "inherited"]
    assert not leaked and "MELCLOUD_PASSWORD" not in env and "RISCO_PIN" not in env
    samples = {p.name.replace(".sample", "") for p in (_REPO_ROOT / "config").glob("*.sample.json")}
    assert {p.name for p in config_dir.iterdir()} == samples


def test_no_app_module_defaults_to_a_live_file_under_the_autoboot_env(tmp_path: Path) -> None:
    """A new store that builds its own ``config/`` path fails here by name."""
    live = json.loads(_run(_LIVE_PATHS_SNIPPET, _autoboot_env(tmp_path)))

    assert live == [], f"take these from src.runtime_files.CONFIG_DIR: {live}"


def test_the_watcher_reports_live_files_only(tmp_path: Path) -> None:
    root, report = tmp_path / "checkout", tmp_path / "report.log"
    (root / "config").mkdir(parents=True)
    (root / "config" / "tariff.sample.json").write_text("{}")
    (root / ".env").write_text("")

    _run(_WATCH_SNIPPET, _autoboot_env(tmp_path / "run"), str(root), str(report))

    touched = {line.split(" ", 1)[1].replace("\\", "/") for line in read_breaches(report)}
    assert touched == {".env", "config/new.json"}


def test_the_write_watch_reports_changes_and_lets_reads_pass(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    (root / "config").mkdir(parents=True)
    (root / "config" / "state.json").write_text("{}")
    (root / ".env").write_text("")

    changes = json.loads(_run(_WATCH_WRITES_SNIPPET, _autoboot_env(tmp_path / "run"), str(root)))

    assert changes == [
        "open config/new.json", "os.rename config/new.json", "os.rename config/state.json",
    ]


def test_a_missing_watch_report_is_not_a_pass(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="NOT CONFIRMED"):
        read_breaches(tmp_path / "never-written.log")


@pytest.mark.parametrize(
    ("name", "live"),
    [
        (".env", True),
        (".env.bak-1", True),
        (".env.example", False),
        ("devices.json", True),
        ("config/webapp_config.json", True),
        ("config/.automation-owner.lock", True),
        ("config/webapp_config.sample.json", False),
        ("config", False),
        ("app/webapp/server.py", False),
    ],
)
def test_which_checkout_files_count_as_live(name: str, live: bool) -> None:
    assert is_live_file(str(_REPO_ROOT / name)) is live


# Serves through the real wrapper with the server swapped for the two discoveries,
# and fails the child the moment either of them opens a socket.
_DISCOVERY_SNIPPET = """
import sys, types
from tests.e2e import _isolation


def refuse_sockets(event, args):
    if event == "socket.__new__":
        raise RuntimeError("discovery opened a socket")


def serve(argv):
    sys.addaudithook(refuse_sockets)
    from src.devices import elgato_client
    from src.energy.meters import athom_client

    print("found", elgato_client._discover_sync(0.1), athom_client._discover_sync(0.1))
    return 0


fake = types.ModuleType("app.webapp.serve")
fake.main = serve
sys.modules["app.webapp.serve"] = fake
sys.exit(_isolation.main([sys.argv[1]]))
"""


def test_the_served_instance_discovers_no_lan_device_and_opens_no_socket(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _DISCOVERY_SNIPPET, str(tmp_path / "report.log")],
        cwd=str(_REPO_ROOT), env=_autoboot_env(tmp_path / "data"), capture_output=True,
        text=True, timeout=60, creationflags=NO_WINDOW,
    )

    assert result.returncode == 0, result.stderr
    assert "found [] []" in result.stdout


# TEST-NET-1: reserved for documentation, so a broken watch reaches no device.
_ELSEWHERE = ("192.0.2.1", 80)


def _connect_blocking() -> None:
    with socket.socket() as sock:
        sock.settimeout(1)
        sock.connect(_ELSEWHERE)


def _send_datagram() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"x", _ELSEWHERE)


def _connect_asyncio() -> None:
    async def connect() -> None:
        await asyncio.wait_for(asyncio.open_connection(*_ELSEWHERE), timeout=1)

    asyncio.run(connect())


def _send_datagram_asyncio() -> None:
    async def send() -> None:
        loop = asyncio.get_running_loop()
        refused = loop.create_future()

        class Protocol(asyncio.DatagramProtocol):
            def error_received(self, exc: Exception) -> None:
                refused.set_exception(exc)

        transport, _ = await loop.create_datagram_endpoint(Protocol, local_addr=("0.0.0.0", 0))
        try:
            transport.sendto(b"x", _ELSEWHERE)
            await asyncio.wait_for(refused, timeout=1)
        finally:
            transport.close()

    asyncio.run(send())


@pytest.mark.parametrize(
    "reach",
    [
        _connect_blocking,
        _send_datagram,
        _connect_asyncio,
        _send_datagram_asyncio,
        lambda: socket.getaddrinfo("nowhere.invalid", 80),
    ],
    ids=["connect", "sendto", "asyncio-connect", "asyncio-sendto", "name-lookup"],
)
def test_a_test_that_leaves_this_machine_is_refused_and_noted(reach, off_host_attempts) -> None:
    with pytest.raises(OSError, match="tests stay on this machine"):
        reach()

    assert [attempt.rsplit(" ", 1)[1] for attempt in off_host_attempts] == ["80"]
    off_host_attempts.clear()  # provoked on purpose; the suite-wide fixture fails the rest


def test_a_second_install_notes_into_the_same_list(off_host_attempts) -> None:
    """``tests.conftest`` imported by name runs the conftest body again; a second
    list would take the asyncio refusals away from the fixture that fails on them."""
    assert watch_off_host() is off_host_attempts


def test_loopback_traffic_is_neither_refused_nor_noted(off_host_attempts) -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        socket.create_connection(server.getsockname(), timeout=1).close()

    assert off_host_attempts == []

"""Keeps the autobooted webapp off the checkout's live files, and reports a breach.

Two halves. :func:`seed_config_dir` and :func:`checkout_env_names` build the
disposable instance's own config root and environment (``conftest._autoboot_env``).
Run as ``python -m tests.e2e._isolation <report> <app.webapp.serve args>``, this
module then serves the app under an audit hook that writes every open, rename,
create or delete of a live file to ``<report>``, which the harness reads once the
server has stopped. The server also runs with mDNS discovery switched off
(:func:`block_lan_discovery`): lights and circuit meters are found with no
configuration at all. The reads that would still reach the host are pinned
(:func:`pin_host_reads`) and every database is created up front
(:func:`seed_databases`), so a screen reads the same on every run. A test process itself reads the checkout's config (its port),
so ``tests/conftest.py`` holds it with :func:`watch_writes` to changing none of
those files, and with :func:`watch_off_host` to reaching nothing off this machine.

Stdlib and python-dotenv only at module level: the hook has to be installed
before any app module is imported.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import re
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Callable, List, Optional

from dotenv import dotenv_values

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SAMPLE_SUFFIX = ".sample.json"
# Gitignored files at the checkout root holding credentials or device keys.
_LIVE_ROOT_FILES = frozenset({"devices.json", "tinytuya.json", "tuya-raw.json", "snapshot.json"})
# The report's first line. A report without it means nothing was watched.
_WATCHING = "watching"
# Audit events that name a file, and which of their arguments are paths.
_PATH_EVENTS = {
    "open": (0,),
    "os.mkdir": (0,),
    "os.remove": (0,),
    "os.rename": (0, 1),
    "os.rmdir": (0,),
    "os.truncate": (0,),
    "sqlite3.connect": (0,),
}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT
_ENV_NAME_RE =re.compile(r"^\s*#?\s*([A-Z][A-Z0-9_]*)=", re.MULTILINE)


def seed_config_dir(dest: Path, root: Path = _REPO_ROOT) -> Path:
    """Fill ``dest`` with every committed ``config/*.sample.json``, under its live name."""
    dest.mkdir(parents=True, exist_ok=True)
    for sample in (root / "config").glob(f"*{_SAMPLE_SUFFIX}"):
        shutil.copyfile(sample, dest / f"{sample.name[: -len(_SAMPLE_SUFFIX)]}.json")
    return dest


def checkout_env_names(root: Path = _REPO_ROOT) -> frozenset:
    """Every variable ``.env`` or ``.env.example`` names, commented-out ones included.

    The test process may already hold them (a ``load_dotenv`` at import time), so
    they are dropped from what the autobooted instance inherits. Names only.
    """
    names = set(dotenv_values(root / ".env"))
    example = root / ".env.example"
    if example.exists():
        names.update(_ENV_NAME_RE.findall(example.read_text(encoding="utf-8")))
    return frozenset(names)


def is_live_file(path: str, root: Path = _REPO_ROOT) -> bool:
    """True for a file the disposable instance must neither read nor write."""
    try:
        relative = os.path.relpath(os.path.abspath(path), root)
    except ValueError:  # another drive
        return False
    parts = Path(os.path.normcase(relative)).parts
    if len(parts) == 1:
        name = parts[0]
        return name in _LIVE_ROOT_FILES or (name.startswith(".env") and name != ".env.example")
    return len(parts) > 1 and parts[0] == "config" and not parts[-1].endswith(_SAMPLE_SUFFIX)


def _as_path(value: object) -> Optional[str]:
    if isinstance(value, (str, bytes, os.PathLike)):
        return os.fsdecode(value)
    return None  # a file descriptor, or no argument


def _is_read(event: str, args: tuple) -> bool:
    # ``open`` reports (path, mode, flags); every other watched event changes something.
    return event == "open" and isinstance(args[2], int) and not args[2] & _WRITE_FLAGS


def _add_hook(note: Callable[[str], None], root: Path, writes_only: bool) -> None:
    def hook(event: str, args: tuple) -> None:
        positions = _PATH_EVENTS.get(event)
        if positions is None or (writes_only and _is_read(event, args)):
            return
        for position in positions:
            path = _as_path(args[position]) if position < len(args) else None
            if path is not None and is_live_file(path, root):
                note(f"{event} {os.path.relpath(os.path.abspath(path), root)}")

    sys.addaudithook(hook)


def watch(report: Path, root: Path = _REPO_ROOT) -> None:
    """Record every touch of a live file under ``root`` in ``report``. Never removed."""
    handle = report.open("w", encoding="utf-8")

    def note(line: str) -> None:
        handle.write(f"{line}\n")
        handle.flush()

    note(_WATCHING)
    _add_hook(note, root, writes_only=False)


def watch_writes(root: Path = _REPO_ROOT) -> List[str]:
    """This process's changes to live files under ``root``, from now on. Never removed."""
    changes: List[str] = []
    _add_hook(changes.append, root, writes_only=True)
    return changes


def _is_off_host(host: object) -> bool:
    """True for a name or address that leads off this machine."""
    name = host.decode(errors="replace") if isinstance(host, bytes) else host
    if not isinstance(name, str) or name in ("", "localhost"):
        return False
    try:
        address = ipaddress.ip_address(name.split("%")[0])
    except ValueError:
        return True  # any other name takes a resolver to find
    return not (address.is_loopback or address.is_unspecified)


def _watch_proactor(check: Callable[[str, tuple], None]) -> None:
    """Hold Windows' asyncio to ``check``: its overlapped I/O raises no audit event."""
    from asyncio.windows_events import IocpProactor

    connect, sendto = IocpProactor.connect, IocpProactor.sendto

    def checked_connect(self, conn, address):
        check("asyncio.connect", address)
        return connect(self, conn, address)

    def checked_sendto(self, conn, buf, flags=0, addr=None):
        if addr is not None:
            check("asyncio.sendto", addr)
        return sendto(self, conn, buf, flags, addr)

    IocpProactor.connect, IocpProactor.sendto = checked_connect, checked_sendto


@functools.cache
def watch_off_host() -> List[str]:
    """Refuse this process's connections, datagrams and lookups that leave the machine.

    Returns the list each refusal is noted in, by event and port and never by
    address. The caller has to fail on that list: product code reads a refused
    device as unreachable and carries on. Never removed, and installed once: a
    conftest imported a second time gets the same list. Child processes are not
    watched.
    """
    attempts: List[str] = []

    def check(event: str, address: tuple) -> None:
        host, port = address[0], address[1]
        if _is_off_host(host):
            attempts.append(f"{event} port {port}")
            raise OSError(f"{event} refused: tests stay on this machine")

    def hook(event: str, args: tuple) -> None:
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            if isinstance(args[1], tuple):  # not a Unix path, nor a connected send
                check(event, args[1])
        elif event == "socket.getaddrinfo":
            check(event, args[:2])

    sys.addaudithook(hook)
    if sys.platform == "win32":
        _watch_proactor(check)
    return attempts


def block_lan_discovery() -> None:
    """Make this process's mDNS browse find nothing, without opening a socket.

    The seeded sample config cannot keep an instance off Elgato lights or circuit
    meters, which need none, and every parallel worker's instance would sweep and
    read them. Call it before the device clients are imported: they bind
    ``browse_mdns`` by name.
    """
    from src.network import lan_discovery

    lan_discovery.browse_mdns = lambda service_type, on_service, timeout_s: None


# One hour exactly: the PWA renders it as a fixed "1 h 00 min", so the label
# cannot cross the hour boundary between two runs the way a live reading does.
SYNTHETIC_UPS_RUNTIME_S = 3600


def _rebind(module: ModuleType, name: str, replacement: object) -> None:
    """Replace ``module.name`` in every loaded module that bound it, so the order of imports does not matter."""
    original = getattr(module, name)
    for loaded in list(sys.modules.values()):
        if getattr(loaded, name, None) is original:
            setattr(loaded, name, replacement)


def pin_ups_reading() -> None:
    """Make this process's UPS read return one fixed, healthy reading.

    The host's own battery or NUT UPS would otherwise be read, and its runtime
    drifts: a label reading ``1 h 05 min`` in one run and ``59 min`` in the next
    changes a screen's control inventory on an unchanged tree.
    """
    from src.energy.meters import ups_client

    def fixed_reading() -> ups_client.UpsState:
        return ups_client.UpsState(
            available=True,
            source="synthetic",
            name="synthetic-ups",
            status="online",
            mains_online=True,
            battery_charge_pct=100.0,
            runtime_seconds=SYNTHETIC_UPS_RUNTIME_S,
            alarms=(),
            updated_at="2000-01-01T00:00:00+00:00",
        )

    _rebind(ups_client, "fetch_ups_state", fixed_reading)


def pin_searxng_reading() -> None:
    """Make this process's search-engine read return one running container, without asking Docker."""
    from src.voice import searxng_client

    def fixed_reading() -> searxng_client.SearxngState:
        return searxng_client.SearxngState(
            available=True,
            container_status="running",
            reachable=True,
            url="http://127.0.0.1:8085",
            updated_at="2000-01-01T00:00:00+00:00",
        )

    _rebind(searxng_client, "fetch_searxng_state", fixed_reading)


SYNTHETIC_PC_FLEET = {
    "active_id": "synthetic-desktop",
    "machines": [
        {"id": "synthetic-desktop", "display_name": "Desktop", "is_host": True, "state": "up", "actions": {}},
        {"id": "synthetic-laptop", "display_name": "Laptop", "state": "down", "actions": {"wake": True}},
    ],
}


def pin_pc_fleet_hub() -> None:
    """Make this process's PC-fleet hub reads answer an invented machine list, without calling the hub."""
    import httpx

    from app.webapp.routers.home import pc_fleet

    async def fixed_reading(url: str) -> httpx.Response:
        return httpx.Response(200, json=SYNTHETIC_PC_FLEET)

    _rebind(pc_fleet, "_hub_get", fixed_reading)


def pin_host_reads() -> None:
    """Pin every read a disposable instance would otherwise take from the machine it runs on."""
    pin_ups_reading()
    pin_searxng_reading()
    pin_pc_fleet_hub()


def seed_databases() -> None:
    """Create every store Settings > Data structure lists, empty.

    Each is otherwise created by the first request that writes it, so the row read
    ``Unknown`` or a table count depending on what had run before.
    """
    from src import telemetry
    from src.data_structure import usage_db_path
    from src.devices.car import tesla_history
    from src.energy.meters import energy_history
    from src.network import network_history, network_survey
    from src.usage_log import UsageLog

    energy_history.init_db()
    telemetry.init_db()
    network_history.init_db()
    network_history.init_internet_samples()
    network_survey.init_db()
    tesla_history.init_db()
    UsageLog(usage_db_path()).insert_rows([])


def read_breaches(report: Path) -> List[str]:
    """The distinct live-file touches in ``report``; raises if nothing was watched."""
    lines = report.read_text(encoding="utf-8").splitlines() if report.exists() else []
    if lines[:1] != [_WATCHING]:
        raise RuntimeError(f"config isolation NOT CONFIRMED: no watch report at {report}")
    return sorted(set(lines[1:]))


def main(argv: List[str]) -> int:
    report, *serve_args = argv
    watch(Path(report))
    block_lan_discovery()
    pin_host_reads()
    seed_databases()
    from app.webapp.serve import main as serve

    return serve(serve_args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

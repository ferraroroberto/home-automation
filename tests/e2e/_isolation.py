"""Keeps the autobooted webapp off the checkout's live files, and reports a breach.

Two halves. :func:`seed_config_dir` and :func:`checkout_env_names` build the
disposable instance's own config root and environment (``conftest._autoboot_env``).
Run as ``python -m tests.e2e._isolation <report> <app.webapp.serve args>``, this
module then serves the app under an audit hook that writes every open, rename,
create or delete of a live file to ``<report>``, which the harness reads once the
server has stopped. The server also runs with mDNS discovery switched off
(:func:`block_lan_discovery`): lights and circuit meters are found with no
configuration at all. A test process itself reads the checkout's config (its port),
so ``tests/conftest.py`` holds it with :func:`watch_writes` to changing none of
those files.

Stdlib and python-dotenv only at module level: the hook has to be installed
before any app module is imported.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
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


def block_lan_discovery() -> None:
    """Make this process's mDNS browse find nothing, without opening a socket.

    The seeded sample config cannot keep an instance off Elgato lights or circuit
    meters, which need none, and every parallel worker's instance would sweep and
    read them. Call it before the device clients are imported: they bind
    ``browse_mdns`` by name.
    """
    from src.network import lan_discovery

    lan_discovery.browse_mdns = lambda service_type, on_service, timeout_s: None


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
    from app.webapp.serve import main as serve

    return serve(serve_args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

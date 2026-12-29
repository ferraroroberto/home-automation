"""Shared atomic write helper.

Single canonical implementation of the write-tmp + ``os.replace`` pattern
that the ``src/`` modules persisting JSON share — plain dict/list
JSON, dataclass JSON, and a couple of camera modules persisting raw JPEG
bytes all use the exact same on-disk swap mechanics. Centralizes only
the write mechanics: callers keep their own read/clean/log logic, since
payload shapes (dict/list/dataclass) and log messages differ by call
site.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

from src.runtime_files import make_dirs, write_bytes

logger = logging.getLogger(__name__)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write raw bytes to ``path`` (write-tmp + ``os.replace``).

    Creates parent directories as needed. The tmp file is ``path`` with
    ``.tmp`` appended to its suffix (e.g. ``foo.json`` -> ``foo.json.tmp``,
    ``foo.jpg`` -> ``foo.jpg.tmp``), matching every duplicated call site
    this replaces.
    """
    make_dirs(path.parent)
    tmp = path.with_suffix(path.suffix + ".tmp")
    write_bytes(tmp, data)
    # security-exempt: a state file of the app, in the folder its owner configured
    os.replace(tmp, path)


def write_json_atomic(
    path: Path,
    data: Any,
    *,
    indent: Optional[int] = 2,
    ensure_ascii: bool = False,
) -> None:
    """Atomically serialize ``data`` as JSON and write it to ``path``.

    Defaults (``indent=2``, ``ensure_ascii=False``) match the majority of
    call sites; pass overrides to reproduce a call site's exact original
    serialization (e.g. ``webapp_config.py`` used bare
    ``json.dumps(payload, indent=2)`` — implicit ``ensure_ascii=True``;
    ``alarm_scene_cursor.py`` used bare ``json.dumps(...)`` — implicit
    ``indent=None, ensure_ascii=True``).
    """
    text = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    atomic_write_bytes(path, text.encode("utf-8"))


def _put_back(path: Path, content: Optional[bytes]) -> None:
    try:
        if content is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, content)
    except OSError as exc:
        # Carry on with the other files: one left behind is better than three.
        logger.error("❌ %s could not be put back after a refused write: %s", path, exc)


def write_together(writes: Sequence[Tuple[Path, Callable[[Path], None]]]) -> None:
    """Write several files so that all of them change or none does.

    Each writer fills a copy beside its file, so a full disk or a value that
    cannot be stored fails while every live file is untouched. Only then are the
    copies renamed into place, and a refused rename puts back those already done.
    """
    copies = {path: path.with_name(f"{path.stem}.new{path.suffix}") for path, _ in writes}
    try:
        for path, write in writes:
            write(copies[path])
        before = {path: path.read_bytes() if path.exists() else None for path in copies}
        moved: List[Path] = []
        try:
            for path, copy in copies.items():
                moved.append(path)
                os.replace(copy, path)
        except OSError:
            for path in moved:
                _put_back(path, before[path])
            raise
    finally:
        for copy in copies.values():
            copy.unlink(missing_ok=True)

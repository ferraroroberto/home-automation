"""
Tuya cover types
================
Which value set a blind takes on its control DPS: the known sets, choosing one
from a reading and the declared values, and the per-device persisted store.
Sends nothing to a device; :mod:`src.devices.tuya.tuya_client` reads and writes.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Optional

import tinytuya

from src._atomic_json import write_json_atomic
from src._schedule_store import StoreUnreadableError
from src._schedule_store import read_json as _read_store_json
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger("tuya")

# The value set a blind takes on its control DPS is local, not the cloud
# schema's: a ``control`` DPS listed as the open / stop / close enum
# can answer ``'1'`` over the LAN and silently ignore a written ``'close'``.
# So each device's set is detected from its own ``status()`` exactly as
# TinyTuya's ``CoverDevice`` does — its ``COVER_TYPES`` value sets, matched
# in its priority order (overlapping values resolve to the commoner type) —
# and cached per device id, persisted to ``COVER_TYPES_FILE`` (gitignored) so
# a restart keeps it.
#
# TinyTuya's table has no ``1_2_3`` set (localtuya's name for open / close /
# stop), which shares ``'1'`` and ``'2'`` with its type 3 and differs only in
# the stop value: a blind of one set acks and ignores the other's. A blind that
# has shown only ``'1'`` / ``'2'`` is therefore numeric with an unproven stop,
# and is refused a stop until it reads ``'0'`` or ``'3'``.
_COVER_TYPE_123 = 101
_COVER_TYPE_NUMERIC = 102
COVER_TYPES: dict[int, dict[str, Any]] = {
    **tinytuya.CoverDevice.COVER_TYPES,
    _COVER_TYPE_123: {"open": "1", "close": "2", "stop": "3", "detect_values": ["1", "2", "3"]},
    _COVER_TYPE_NUMERIC: {"open": "1", "close": "2", "stop": None, "detect_values": ["1", "2"]},
}
_COVER_TYPE_PRIORITY = (1, 8, _COVER_TYPE_NUMERIC, 3, _COVER_TYPE_123, 4, 5, 7, 2, 6)
# Products whose local value set is settled by what their blinds accept and
# report, because a resting ``'1'`` / ``'2'`` can never tell it. This one
# reports only ``'1'``, ``'2'`` and ``'3'``, and after an acked ``'0'`` its DPS
# still shows the previous move.
_PRODUCT_COVER_TYPES: dict[str, int] = {"TtXKwTMwiPpURWLJ": _COVER_TYPE_123}
cover_types: dict[str, int] = {}
COVER_TYPES_FILE = CONFIG_DIR / "tuya_cover_types.json"
# Guards the cover-type store's load-modify-save in remember_cover_type: the
# webapp polls every blind concurrently on worker threads, so two blinds
# learning their type in the same poll can each load the same old contents
# and the second write drops the first blind's entry.
_cover_types_file_lock = threading.Lock()


def product_cover_type(device: dict[str, Any]) -> Optional[int]:
    """The settled cover type of this blind's product, if it has one."""
    return _PRODUCT_COVER_TYPES.get(str(device.get("product_id") or device.get("productId") or ""))


def declared_cover_types(declared: tuple[Any, ...]) -> list[int]:
    """The cover types a DPS's declared values allow: those whose stop is
    declared too, else those whose open and close are."""
    moves = [
        t for t in _COVER_TYPE_PRIORITY
        if COVER_TYPES[t]["open"] in declared and COVER_TYPES[t]["close"] in declared
    ]
    return [t for t in moves if COVER_TYPES[t]["stop"] in declared] or moves


def contradicted(type_id: int, declared: tuple[Any, ...]) -> bool:
    """Whether the declared values rule ``type_id`` out.

    Values sharing nothing with the type say nothing about it: a cloud schema
    can list action words for a blind that speaks numbers over the LAN.
    """
    shared = any(value in declared for value in COVER_TYPES[type_id]["detect_values"])
    return shared and type_id not in declared_cover_types(declared)


def detect_cover_type(
    current: Any, declared: tuple[Any, ...] = (), known: Optional[int] = None
) -> Optional[int]:
    """The cover type ``current`` shows, or None (never a guess).

    Types share values, so one reading can be ambiguous. Declared values the
    reading belongs to decide; otherwise a ``known`` type the reading fits is
    kept, and the priority order is the last resort.
    """
    if current is None:
        return None
    matches = [t for t in _COVER_TYPE_PRIORITY if current in COVER_TYPES[t]["detect_values"]]
    if current in declared:
        allowed = declared_cover_types(declared)
        matches = [t for t in matches if t in allowed]
    if known in matches:
        return known
    return matches[0] if matches else None


def known_cover_type(device_id: str) -> Optional[int]:
    """This blind's cover type from the cache, else the persisted store."""
    cached = cover_types.get(device_id)
    return cached if cached is not None else _load_cover_types().get(device_id)


def _parse_cover_types(raw: Any) -> dict[str, int]:
    """Validate a parsed cover-type store body into ``{device_id: type_id}``."""
    if not isinstance(raw, dict):
        logger.warning("⚠️ Tuya cover-type store %s is not an object — ignored", COVER_TYPES_FILE)
        return {}
    return {
        str(device_id): int(type_id)
        for device_id, type_id in raw.items()
        if str(type_id).isdigit() and int(type_id) in COVER_TYPES
    }


def _load_cover_types() -> dict[str, int]:
    """The persisted ``{device_id: cover type}`` store; empty when absent or unusable.

    Unreadable or malformed content is ignored (logged), never overwritten
    blind: the blind is simply detected live as before. Only safe for the
    *read* path — :func:`remember_cover_type`'s read-modify-write must tell
    "unreadable" apart from "genuinely empty" instead (see there).
    """
    try:
        raw = _read_store_json(COVER_TYPES_FILE, {})
    except StoreUnreadableError as exc:
        logger.warning("⚠️ Tuya cover-type store %s unreadable: %s", COVER_TYPES_FILE, exc)
        return {}
    return _parse_cover_types(raw)


def remember_cover_type(device_id: str, type_id: int, reading: Any) -> None:
    """Cache this blind's cover type and persist it so a restart keeps it.

    A blind can read a value in no detect set when a fresh process
    looks at it, leaving a detection read nothing to match. The type is a
    fixed property of the hardware: learn it from any status that does show a
    known value (the passive poll reads one anyway), and keep it across restarts.

    The whole load-modify-save is serialised by ``_cover_types_file_lock``
    (concurrent blinds learning their type in the same poll must not clobber
    each other) and skips the persist entirely — keeping only the in-memory
    cache — when the store exists but can't be read, rather than folding that
    failure into "empty" and writing it back over every other blind's type.
    """
    if cover_types.get(device_id) == type_id:
        return
    cover_types[device_id] = type_id
    logger.info("ℹ️ Tuya cover %s is cover type %d (DPS reads %r)", device_id, type_id, reading)
    with _cover_types_file_lock:
        try:
            raw = _read_store_json(COVER_TYPES_FILE, {})
        except StoreUnreadableError as exc:
            logger.warning(
                "⚠️ Tuya cover-type store %s unreadable — skipping persist for %s "
                "(kept in memory only): %s",
                COVER_TYPES_FILE, device_id, exc,
            )
            return
        stored = _parse_cover_types(raw)
        if stored.get(device_id) == type_id:
            return
        stored[device_id] = type_id
        try:
            write_json_atomic(COVER_TYPES_FILE, stored)
        except OSError as exc:
            logger.warning("⚠️ Could not persist Tuya cover type for %s: %s", device_id, exc)

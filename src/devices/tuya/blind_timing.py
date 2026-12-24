"""Each blind's travel time, the one thing its position presets are computed from.

A blind reports no position, so the time it takes to travel end to end, down
and up separately, is measured once and stored per device in the gitignored
``config/blind_timing.json``. Blinds that share a ``group`` name run at the
same speed: calibrating one stores the figure for all of them, while an edit
changes only the blind edited.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

TIMING_PATH = CONFIG_DIR / "blind_timing.json"

Direction = Literal["down", "up"]
DIRECTIONS: tuple[str, ...] = ("down", "up")

# A travel time outside this range is a mistyped value or a calibration left
# running, never a real blind.
MIN_TRAVEL_S = 3.0
MAX_TRAVEL_S = 300.0


@dataclass(frozen=True)
class BlindTiming:
    """One blind's travel seconds each way; ``None`` is not yet measured."""

    down_s: Optional[float] = None
    up_s: Optional[float] = None
    group: str = ""

    @property
    def complete(self) -> bool:
        return self.down_s is not None and self.up_s is not None

    def travel_s(self, direction: str) -> Optional[float]:
        return self.down_s if direction == "down" else self.up_s


def valid_travel(seconds: Any) -> float:
    """``seconds`` as a travel time; raises :class:`ValueError` outside the range."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError("travel time must be a number of seconds")
    if not MIN_TRAVEL_S <= seconds <= MAX_TRAVEL_S:
        raise ValueError(
            f"travel time must be between {MIN_TRAVEL_S:g} and {MAX_TRAVEL_S:g} seconds"
        )
    return round(float(seconds), 1)


def _clean(raw: Any) -> BlindTiming:
    if not isinstance(raw, dict):
        return BlindTiming()
    values: Dict[str, Optional[float]] = {}
    for key in ("down_s", "up_s"):
        try:
            values[key] = valid_travel(raw.get(key))
        except ValueError:
            values[key] = None
    return BlindTiming(group=str(raw.get("group") or "").strip(), **values)


def load_blind_timings(path: Optional[Path] = None) -> Dict[str, BlindTiming]:
    """``{device_id: timing}``, empty when the file is absent."""
    raw = read_json(Path(path) if path is not None else TIMING_PATH, None)
    blinds = raw.get("blinds") if isinstance(raw, dict) else None
    if not isinstance(blinds, dict):
        return {}
    return {str(device_id): _clean(entry) for device_id, entry in blinds.items()}


def load_blind_timing(device_id: str) -> BlindTiming:
    return load_blind_timings().get(device_id, BlindTiming())


def _save(timings: Dict[str, BlindTiming]) -> None:
    write_json_atomic(
        TIMING_PATH, {"blinds": {device_id: asdict(t) for device_id, t in timings.items()}}
    )
    logger.info("💾 Saved blind timing to %s", TIMING_PATH)


def update_blind_timing(device_id: str, changes: Dict[str, Any]) -> BlindTiming:
    """Apply an edit of ``down_s`` / ``up_s`` / ``group`` to one blind.

    A ``None`` travel time clears it. A blind joining a group takes, for each
    direction it has no figure for, the one a group mate already has.
    """
    timings = load_blind_timings()
    timing = timings.get(device_id, BlindTiming())
    for key in ("down_s", "up_s"):
        if key in changes:
            value = changes[key]
            timing = replace(timing, **{key: None if value is None else valid_travel(value)})
    if "group" in changes:
        group = str(changes["group"] or "").strip()
        timing = replace(timing, group=group)
        for mate in (t for d, t in timings.items() if d != device_id and group and t.group == group):
            timing = replace(
                timing,
                down_s=timing.down_s if timing.down_s is not None else mate.down_s,
                up_s=timing.up_s if timing.up_s is not None else mate.up_s,
            )
    timings[device_id] = timing
    _save(timings)
    logger.info(
        "ℹ️ Blind %s: travel times typed in, down %s s, up %s s", device_id, timing.down_s,
        timing.up_s,
    )
    return timing


def record_calibration(device_id: str, direction: str, seconds: float) -> BlindTiming:
    """Store a measured travel time for the blind and every blind in its group."""
    value = valid_travel(seconds)
    key = "down_s" if direction == "down" else "up_s"
    timings = load_blind_timings()
    timing = replace(timings.get(device_id, BlindTiming()), **{key: value})
    timings[device_id] = timing
    if timing.group:
        for other, mate in list(timings.items()):
            if mate.group == timing.group:
                timings[other] = replace(mate, **{key: value})
    _save(timings)
    logger.info("ℹ️ Blind %s: %s travel measured, %.1f s", device_id, direction, value)
    return timing

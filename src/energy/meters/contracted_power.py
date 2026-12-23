"""Contracted-power overload tracking: warn before the meter's power control trips.

The smart meter cuts the supply when grid import stays above the contracted
power for too long. How long is a time-current curve, not a fixed tolerance:
the further over, the sooner it trips. :data:`TRIP_CURVE` holds a conservative
reading of that curve; the sources and the reasoning behind every number are in
``docs/energy/contracted-power.md``.

:class:`OverloadTracker` is the pure detector. It is fed one live import reading
at a time and adds up how much of the trip allowance has been used, as
``elapsed / trip_time(overload)`` summed over the readings, so a mix of mild and
heavy overload is charged at each one's own rate. It reports one warning per
episode when the used fraction reaches the configured warning point, and resets
when import drops back to the contracted power or below. Its clock is the
caller's, so tests drive it with a fake one.

The alert settings (:class:`ContractedPowerAlertPrefs`) live in gitignored
``config/contracted_power_alert.json`` (committed ``…sample.json``). The
contracted kW itself is not stored here: it stays in ``config/tariff.json``
(:meth:`src.energy.billing.tariff.Tariff.contracted_power_kw`) so the cost model and the
alert read one value.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src._atomic_json import write_json_atomic
from src._schedule_store import read_json
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "contracted_power_alert.json"

# (upper bound of import ÷ contracted power, seconds the meter may allow there).
# Each band takes the shortest time its sources support, so the warning comes
# early rather than late; docs/energy/contracted-power.md § "The curve this app uses"
# cites each row.
#   ≤ 1.13 ×: UNE 20317 / RU 6101B conventional non-trip current; the standard
#             gives at least an hour here.
#   ≤ 1.45 ×: the thermal-trip band (1.13 to 1.45 × In); the meter is allowed to
#             trip anywhere inside it. Bench readings ran 1.2 × for over 15 min,
#             so 10 min is the floor used.
#   ≤ 2.0 ×:  bench reading of 2 × tripped in about 3 min; 2 min is used.
#   above:    bench reading of 2.2 × tripped in 23 s; 20 s is used.
TRIP_CURVE: Tuple[Tuple[float, float], ...] = (
    (1.13, 3600.0),
    (1.45, 600.0),
    (2.0, 120.0),
    (float("inf"), 20.0),
)

# A gap longer than this between two readings (a stalled read, a restart) is
# charged as this long, not as the whole gap: a reading that is missing says
# nothing about the load, and one stale gap must not fire a false warning.
MAX_READING_GAP_S = 60.0

# Summing elapsed/trip-time in floats lands a hair under an exact share (30 ×
# 10/600 is 0.4999…), which would push the warning one reading late.
_FRACTION_EPSILON = 1e-9

_MIN_WARN_FRACTION = 0.1
_MAX_WARN_FRACTION = 0.9


def trip_seconds(ratio: float) -> Optional[float]:
    """Seconds the meter may allow at ``ratio`` × contracted power; ``None`` at or under it."""
    if ratio <= 1.0:
        return None
    for upper, seconds in TRIP_CURVE:
        if ratio <= upper:
            return seconds
    return TRIP_CURVE[-1][1]


def trip_curve_payload() -> List[Dict[str, Any]]:
    """The curve as JSON rows for the Settings sheet (``up_to`` is ``None`` for the last band)."""
    rows: List[Dict[str, Any]] = []
    for upper, seconds in TRIP_CURVE:
        rows.append({"up_to": None if upper == float("inf") else upper, "seconds": seconds})
    return rows


# ----------------------------------------------------------------- prefs


@dataclass(frozen=True)
class ContractedPowerAlertPrefs:
    """Whether to warn, at what share of the trip allowance, and on which channels."""

    enabled: bool = True
    warn_fraction: float = 0.5
    telegram: bool = True
    voice: bool = True


def clamp_warn_fraction(value: Any) -> float:
    """``value`` as a warning fraction inside the allowed range; raises on a non-number."""
    fraction = float(value)
    if fraction != fraction:  # NaN
        raise ValueError("warn_fraction must be a number")
    return min(_MAX_WARN_FRACTION, max(_MIN_WARN_FRACTION, fraction))


def load_alert_prefs(path: Optional[Path] = None) -> ContractedPowerAlertPrefs:
    """Saved prefs, or the defaults when the file is absent or not an object."""
    target = Path(path) if path is not None else DEFAULT_PATH
    raw = read_json(target, None)
    if not isinstance(raw, dict):
        return ContractedPowerAlertPrefs()
    defaults = ContractedPowerAlertPrefs()
    try:
        fraction = clamp_warn_fraction(raw.get("warn_fraction", defaults.warn_fraction))
    except (TypeError, ValueError):
        fraction = defaults.warn_fraction
    return ContractedPowerAlertPrefs(
        enabled=bool(raw.get("enabled", defaults.enabled)),
        warn_fraction=fraction,
        telegram=bool(raw.get("telegram", defaults.telegram)),
        voice=bool(raw.get("voice", defaults.voice)),
    )


def save_alert_prefs(prefs: ContractedPowerAlertPrefs, path: Optional[Path] = None) -> None:
    """Atomically persist the alert prefs."""
    target = Path(path) if path is not None else DEFAULT_PATH
    write_json_atomic(target, asdict(prefs))
    logger.info("💾 Saved contracted-power alert prefs to %s", target)


# --------------------------------------------------------------- tracker


@dataclass(frozen=True)
class OverloadUpdate:
    """What one reading changed.

    ``event`` is ``"start"`` (import went over the contracted power), ``"warn"``
    (the used share reached the warning point; once per episode), ``"end"``
    (import dropped back under; the episode is over) or ``None``.
    """

    event: Optional[str]
    import_w: float
    contracted_w: float
    over_s: float
    used_fraction: float
    remaining_s: Optional[float]
    peak_w: float


class OverloadTracker:
    """Accumulates trip-allowance use across one over-limit episode at a time."""

    def __init__(self) -> None:
        self._start: Optional[float] = None
        self._last: Optional[float] = None
        self._used = 0.0
        self._warned = False
        self._peak_w = 0.0

    @property
    def in_episode(self) -> bool:
        """Whether import is currently above the contracted power."""
        return self._start is not None

    def update(
        self, now: float, import_w: float, contracted_w: float, warn_fraction: float
    ) -> OverloadUpdate:
        """Feed one reading taken at monotonic time ``now``; return what changed."""
        ratio = import_w / contracted_w if contracted_w > 0 else 0.0
        trip_s = trip_seconds(ratio)

        if trip_s is None:
            if self._start is None:
                return OverloadUpdate(None, import_w, contracted_w, 0.0, 0.0, None, 0.0)
            ended = OverloadUpdate(
                "end", import_w, contracted_w, now - self._start, self._used, None, self._peak_w
            )
            self._reset()
            return ended

        event: Optional[str] = None
        if self._start is None:
            self._start = now
            event = "start"
        elif self._last is not None:
            elapsed = min(max(0.0, now - self._last), MAX_READING_GAP_S)
            self._used += elapsed / trip_s
        self._last = now
        self._peak_w = max(self._peak_w, import_w)

        if not self._warned and self._used >= warn_fraction - _FRACTION_EPSILON:
            self._warned = True
            event = "warn"
        remaining = max(0.0, (1.0 - self._used) * trip_s)
        return OverloadUpdate(
            event, import_w, contracted_w, now - self._start, self._used, remaining, self._peak_w
        )

    def _reset(self) -> None:
        self._start = None
        self._last = None
        self._used = 0.0
        self._warned = False
        self._peak_w = 0.0

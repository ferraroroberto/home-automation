"""Manual overrides: a person's setpoint or mode change holds until the next schedule entry.

The temperature rule steers a unit's setpoint all day, so without this a change
made by hand is written over within minutes. :class:`OverrideTracker` keeps, per
unit, the states the engine expects to read back and the override in force.

A change made in the app is reported to it. One made on the unit's remote or in
the vendor app is found by comparing a read with those expected states. Two
things keep the engine's own writes from looking like a person's:

* a read is judged only ``SETTLE_S`` after the last write, because the cloud can
  echo a command and then briefly report the older state;
* the state from before a write stays expected until the new one is read back,
  so a unit that ignored or half took a command is not an override.

UI-free: every clock is passed in. See ``docs/climate/hvac.md`` § "Manual override".
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src import activity_log
from src._atomic_json import write_json_atomic
from src._schedule_store import ScheduleCore, next_fire
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import to_home_wall

logger = logging.getLogger(__name__)

OVERRIDES_FILE_NAME = "hvac_overrides.json"
SOURCE_APP = "app"
SOURCE_REMOTE = "remote"

#: Seconds after a write before a read of the unit is judged.
SETTLE_S = 120.0
#: Commands a unit never confirmed that are still remembered as the engine's own.
_MAX_KNOWN = 4


@dataclass(frozen=True)
class UnitState:
    """A mode and setpoint; ``None`` is "not known" and matches any reading."""

    operation_mode: Optional[str] = None
    set_temperature: Optional[float] = None

    def matches(self, unit: DeviceInfo) -> bool:
        """True when the unit reads as this state, allowing for its own clamp and rounding."""
        if self.operation_mode is not None and unit.operation_mode != self.operation_mode:
            return False
        if self.set_temperature is None or unit.set_temperature is None:
            return True
        wanted = self.set_temperature
        bounds = unit.temp_ranges.get(unit.operation_mode or "")
        if bounds:
            wanted = max(bounds[0], min(bounds[1], wanted))
        return abs(wanted - unit.set_temperature) < (float(unit.temp_step) or 0.5)

    def after(self, operation_mode: Optional[str], set_temperature: Optional[float]) -> "UnitState":
        """This state once a write of these fields lands (``None`` = field not written).

        A mode change without a setpoint leaves the setpoint unknown: a unit may
        keep one per mode.
        """
        mode = operation_mode or self.operation_mode
        if set_temperature is None and mode == self.operation_mode:
            set_temperature = self.set_temperature
        return UnitState(mode, set_temperature)


@dataclass(frozen=True)
class Override:
    """A person's change in force on one unit."""

    state: UnitState
    since: str  # aware ISO timestamp
    source: str  # SOURCE_APP | SOURCE_REMOTE

    def applied_to(self, profile: Mapping[str, Any]) -> Dict[str, Any]:
        """``profile`` with the person's mode and setpoint in place of its own.

        For the writes that restart a stuck unit, which must not undo the change.
        """
        if profile.get("power") is False:
            return dict(profile)
        chosen = {k: v for k, v in asdict(self.state).items() if v is not None}
        return {**profile, **chosen}


@dataclass
class _Unit:
    known: List[UnitState] = field(default_factory=list)  # newest command last
    written_at: float = 0.0  # wall clock, so a restart keeps the settle window
    override: Optional[Override] = None


def _state_from(raw: Any) -> UnitState:
    return UnitState(raw.get("operation_mode"), raw.get("set_temperature"))


def _unit_from(raw: Any) -> _Unit:
    held = raw.get("override")
    override = None
    if held:
        if datetime.fromisoformat(held["since"]).tzinfo is None:
            raise ValueError("override start has no time zone")
        override = Override(_state_from(held["state"]), held["since"], held["source"])
    return _Unit([_state_from(s) for s in raw["known"]], float(raw["written_at"]), override)


def override_ends_at(
    override: Override, entries: Sequence[ScheduleCore]
) -> Optional[datetime]:
    """When the override ends: the unit's first run after it began, ``None`` if there is none.

    Worked out from the current entries, so editing the schedule moves the end.
    """
    since = datetime.fromisoformat(override.since)
    runs = [run for run in (next_fire(entry, since) for entry in entries) if run]
    return min(runs) if runs else None


class OverrideTracker:
    """What the engine expects of each unit, and which units a person has overridden.

    Persisted under ``logs/`` so a restart keeps an override, and still finds a
    change made on the remote while the app was down.
    """

    def __init__(self) -> None:
        self._units: Dict[str, _Unit] = self._load()
        self._locks: Dict[str, asyncio.Lock] = {}

    @property
    def path(self) -> Path:
        # Read at call time so a redirected logs directory (tests) is honoured.
        return activity_log.LOGS_DIR / OVERRIDES_FILE_NAME

    def _load(self) -> Dict[str, _Unit]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return {str(uid): _unit_from(entry) for uid, entry in raw.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("⚠️ HVAC overrides unreadable, starting empty: %s", exc)
            return {}

    def _save(self) -> None:
        try:
            write_json_atomic(
                self.path, {uid: asdict(unit) for uid, unit in self._units.items()}, indent=None
            )
        except OSError as exc:
            logger.warning("⚠️ Could not persist HVAC overrides: %s", exc)

    def lock(self, uid: str) -> asyncio.Lock:
        """Held around a write, so an engine write never lands on top of a person's."""
        return self._locks.setdefault(uid, asyncio.Lock())

    def active(self, uid: str) -> Optional[Override]:
        unit = self._units.get(uid)
        return unit.override if unit else None

    def expected_mode(self, uid: str) -> Optional[str]:
        """The mode the unit should be in now, ``None`` when not known."""
        unit = self._units.get(uid)
        if unit is None:
            return None
        if unit.override is not None:
            return unit.override.state.operation_mode
        return unit.known[-1].operation_mode if unit.known else None

    # ------------------------------------------------------------- writes
    def engine_wrote(self, uid: str, profile: Mapping[str, Any], now: float) -> None:
        """Expect ``profile`` too. Called before the write, which may half apply."""
        unit = self._units.setdefault(uid, _Unit())
        unit.written_at = now
        if unit.known and profile.get("power") is not False:
            new = unit.known[-1].after(
                profile.get("operation_mode"), profile.get("set_temperature")
            )
            if new != unit.known[-1]:
                unit.known = (unit.known + [new])[-_MAX_KNOWN:]
        self._save()

    def settle_from(self, uid: str, now: float) -> None:
        """A write just finished: restart the settle window."""
        self._units.setdefault(uid, _Unit()).written_at = now
        self._save()

    # ---------------------------------------------------------- overrides
    def hold(
        self,
        uid: str,
        *,
        set_temperature: Optional[float],
        operation_mode: Optional[str],
        now: datetime,
    ) -> Override:
        """Put a change made through the app in force; the fields not changed carry over."""
        unit = self._units.setdefault(uid, _Unit())
        if unit.override is not None:
            base = unit.override.state
        else:
            base = unit.known[-1] if unit.known else UnitState()
        unit.override = Override(
            base.after(operation_mode, set_temperature), to_home_wall(now).isoformat(), SOURCE_APP
        )
        unit.written_at = now.timestamp()
        self._save()
        return unit.override

    def restore(self, uid: str, held: Override, before: Optional[Override]) -> None:
        """Undo ``held`` after its write failed, unless something replaced it meanwhile."""
        unit = self._units.get(uid)
        if unit is not None and unit.override is held:
            unit.override = before
            self._save()

    def clear(self, uid: str, *, relearn: bool = False) -> Optional[Override]:
        """End the unit's override and return it.

        The state it held is what the engine now expects, so it is not taken for
        a new change; with ``relearn`` the next read decides instead.
        """
        unit = self._units.get(uid)
        if unit is None or unit.override is None:
            return None
        ended, unit.override = unit.override, None
        unit.known = [] if relearn else [ended.state]
        self._save()
        return ended

    def forget(self, uid: str) -> None:
        """Drop a unit no rule or schedule drives: there is nothing to override."""
        if self._units.pop(uid, None) is not None:
            self._save()

    def forget_all(self) -> None:
        if self._units:
            self._units = {}
            self._save()

    def observe(
        self, unit: DeviceInfo, now: float, now_home: datetime, *, judge: bool
    ) -> Optional[Override]:
        """Compare one read with what is expected; returns an override it uncovered.

        ``judge`` is False while a schedule check or idle recovery may be power
        cycling the unit. An off unit is not judged either: what it reads
        matters once it runs.
        """
        entry = self._units.setdefault(unit.unit_id, _Unit())
        if not unit.reachable or 0 <= now - entry.written_at < SETTLE_S:
            return None
        seen = UnitState(unit.operation_mode, unit.set_temperature)
        if not entry.known and entry.override is None:
            entry.known = [seen]
            self._save()
            return None
        if not judge or unit.power is not True:
            return None
        if entry.override is not None:
            if entry.override.state != seen:  # changed again by hand, or rounded by the unit
                entry.override = Override(seen, entry.override.since, entry.override.source)
                self._save()
            return None
        if entry.known[-1].matches(unit):
            if entry.known != [seen]:
                entry.known = [seen]
                self._save()
            return None
        if any(state.matches(unit) for state in entry.known[:-1]):
            return None
        entry.override = Override(seen, to_home_wall(now_home).isoformat(), SOURCE_REMOTE)
        self._save()
        return entry.override

"""Manual overrides: a unit a person set differently holds until the next schedule entry.

The temperature rule steers a unit's setpoint all day, so without this a change
made by hand is written over within minutes. :class:`OverrideTracker` keeps, per
unit, the states the engine expects to read back and the override in force.
Power, fan speed and vanes are expected only while a schedule sets them, so a
unit driven by a rule alone is switched on and off freely.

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
from dataclasses import asdict, dataclass, field, replace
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


#: The settings the rule never steers: expected only when a schedule sets them.
_PLAN_FIELDS = ("power", "fan_speed", "vane_vertical_direction", "vane_horizontal_direction")


@dataclass(frozen=True)
class UnitState:
    """What a unit is set to; ``None`` is "not known" and matches any reading."""

    operation_mode: Optional[str] = None
    set_temperature: Optional[float] = None
    power: Optional[bool] = None
    fan_speed: Optional[str] = None
    vane_vertical_direction: Optional[str] = None
    vane_horizontal_direction: Optional[str] = None

    @classmethod
    def read(cls, unit: DeviceInfo) -> "UnitState":
        return cls(
            unit.operation_mode, unit.set_temperature, unit.power, unit.fan_speed,
            unit.vane_vertical, unit.vane_horizontal,
        )

    def under(self, plan: Optional["UnitState"]) -> "UnitState":
        """This state beside what the schedule wants now (``plan``).

        The plan fills the settings not known yet. Without one nothing drives
        them, so they are dropped.
        """
        return replace(self, **{
            name: None if plan is None
            else getattr(plan, name) if getattr(self, name) is None
            else getattr(self, name)
            for name in _PLAN_FIELDS
        })

    def limited_to(self, other: "UnitState") -> "UnitState":
        """This state without the schedule settings ``other`` does not expect."""
        return replace(self, **{n: None for n in _PLAN_FIELDS if getattr(other, n) is None})

    def matches(self, unit: DeviceInfo) -> bool:
        """True when the unit reads as this state, allowing for its own clamp and rounding.

        A unit that is off as expected matches, whatever else it holds.
        """
        if self.power is not None and unit.power is not self.power:
            return False
        if self.power is False:
            return True
        if self.operation_mode is not None and unit.operation_mode != self.operation_mode:
            return False
        seen = UnitState.read(unit)
        for name in _PLAN_FIELDS[1:]:
            wanted, got = getattr(self, name), getattr(seen, name)
            # A speed the unit does not have is one it can never read back.
            if name == "fan_speed" and unit.fan_speeds and wanted not in unit.fan_speeds:
                continue
            # A vane the unit cannot steer may report anything.
            if name.startswith("vane_") and not getattr(unit, "has_" + name.removesuffix("_direction")):
                continue
            if wanted is not None and got is not None and wanted != got:
                return False
        if self.set_temperature is None or unit.set_temperature is None:
            return True
        wanted_c = self.set_temperature
        bounds = unit.temp_ranges.get(unit.operation_mode or "")
        if bounds:
            wanted_c = max(bounds[0], min(bounds[1], wanted_c))
        return abs(wanted_c - unit.set_temperature) < (float(unit.temp_step) or 0.5)

    def after(self, change: Mapping[str, Any]) -> "UnitState":
        """This state once a write of ``change`` lands (absent or ``None`` = not written).

        A mode change without a setpoint leaves the setpoint unknown: a unit may
        keep one per mode.
        """
        mode = change.get("operation_mode") or self.operation_mode
        set_temperature = change.get("set_temperature")
        if set_temperature is None and mode == self.operation_mode:
            set_temperature = self.set_temperature
        written = {n: change[n] for n in _PLAN_FIELDS if change.get(n) is not None}
        return replace(self, operation_mode=mode, set_temperature=set_temperature, **written)


@dataclass(frozen=True)
class Override:
    """A person's change in force on one unit."""

    state: UnitState
    since: str  # aware ISO timestamp
    source: str  # SOURCE_APP | SOURCE_REMOTE

    def applied_to(self, profile: Mapping[str, Any]) -> Dict[str, Any]:
        """``profile`` with the person's own settings in place of its own.

        For the writes that restart a stuck unit, which must not undo the change.
        """
        if profile.get("power") is False:
            return dict(profile)
        if self.state.power is False:
            return {"power": False}
        chosen = {k: v for k, v in asdict(self.state).items() if v is not None}
        return {**profile, **chosen}


@dataclass
class _Unit:
    known: List[UnitState] = field(default_factory=list)  # newest command last
    written_at: float = 0.0  # wall clock, so a restart keeps the settle window
    override: Optional[Override] = None


def _state_from(raw: Any) -> UnitState:
    return UnitState(**{name: raw.get(name) for name in UnitState.__dataclass_fields__})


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

    # ------------------------------------------------------------- writes
    def engine_wrote(self, uid: str, profile: Mapping[str, Any], now: float) -> None:
        """Expect ``profile`` too. Called before the write, which may half apply.

        A restart of an overridden unit resends the person's own settings, so it
        leaves what the engine expects as it was.
        """
        unit = self._units.setdefault(uid, _Unit())
        unit.written_at = now
        if unit.override is None:
            # With nothing read yet, the state before the write matches anything.
            known = unit.known or [UnitState()]
            new = known[-1].after(profile)
            if new != known[-1]:
                unit.known = (known + [new])[-_MAX_KNOWN:]
        self._save()

    def settle_from(self, uid: str, now: float) -> None:
        """A write just finished: restart the settle window."""
        self._units.setdefault(uid, _Unit()).written_at = now
        self._save()

    # ---------------------------------------------------------- overrides
    def _expected(self, uid: str, plan: Optional[UnitState]) -> UnitState:
        unit = self._units.get(uid)
        known = unit.known[-1] if unit and unit.known else UnitState()
        return known.under(plan)

    def departs(
        self, uid: str, change: Mapping[str, Any], plan: Optional[UnitState]
    ) -> bool:
        """Whether a change made through the app touches what the unit is expected to be.

        Any setpoint does, except on a unit the schedule has off that stays off.
        Home Assistant and the voice assistant send the mode with every power-on;
        a mode the unit is already in is not a change.
        """
        baseline = self._expected(uid, plan)
        held = self.active(uid)
        current = held.state if held else baseline
        new = current.after(change).limited_to(current)
        if held is None and baseline.power is False and new.power is False:
            return False
        return change.get("set_temperature") is not None or new != current

    def hold(
        self, uid: str, change: Mapping[str, Any], *, plan: Optional[UnitState], now: datetime
    ) -> Optional[Override]:
        """Put a change made through the app in force; the fields not changed carry over.

        ``None`` when the change puts the unit back where the schedule has it.
        """
        unit = self._units.setdefault(uid, _Unit())
        baseline = self._expected(uid, plan)
        base = unit.override.state if unit.override else baseline
        new = base.after(change).under(plan).limited_to(baseline)
        back = (baseline.power is False and new.power is False) or (
            change.get("set_temperature") is None and new == baseline
        )
        unit.override = None if back else Override(new, to_home_wall(now).isoformat(), SOURCE_APP)
        unit.written_at = now.timestamp()
        self._save()
        return unit.override

    def restore(self, uid: str, held: Optional[Override], before: Optional[Override]) -> None:
        """Undo ``held`` after its write failed, unless something replaced it meanwhile."""
        unit = self._units.get(uid)
        if unit is not None and unit.override is held:
            unit.override = before
            self._save()

    def clear(self, uid: str, *, relearn: bool = False) -> Optional[Override]:
        """End the unit's override and return it.

        The state it held is what the engine now expects, so it is not taken for
        a new change; with ``relearn`` the next read and the schedule decide.
        """
        unit = self._units.get(uid)
        if unit is None or unit.override is None:
            return None
        ended, unit.override = unit.override, None
        kept = ended.state.limited_to(unit.known[-1]) if unit.known else ended.state
        unit.known = [] if relearn else [kept]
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
        self,
        unit: DeviceInfo,
        now: float,
        now_home: datetime,
        *,
        plan: Optional[UnitState],
        judge: bool,
    ) -> Optional[Override]:
        """Compare one read with what is expected; returns an override it uncovered.

        ``plan`` is what the schedule wants now, ``None`` when no entry has run.
        ``judge`` is False while a schedule check or idle recovery may be power
        cycling the unit. Without a planned power an off unit is not judged: what
        it reads matters once it runs.
        """
        entry = self._units.setdefault(unit.unit_id, _Unit())
        if not unit.reachable or unit.power is None or 0 <= now - entry.written_at < SETTLE_S:
            return None
        seen = UnitState.read(unit)
        if not entry.known and entry.override is None:
            # Mode and setpoint are learned from the unit; the rest is the plan's.
            entry.known = [UnitState(seen.operation_mode, seen.set_temperature).under(plan)]
            self._save()
        if not judge:
            return None
        expected = self._expected(unit.unit_id, plan)
        if unit.power is False and expected.power is None:
            return None
        # An off unit keeps whatever mode and setpoint it had: not a change.
        read = seen if unit.power else replace(expected, power=False)
        if entry.override is not None:
            held = entry.override.state
            if expected.power is not None and held.power is not expected.power and expected.matches(unit):
                entry.override = None  # switched back by hand
                self._save()
                return None
            now_held = read.under(plan).limited_to(expected) if unit.power else replace(held, power=False)
            if held != now_held:  # changed again by hand, or rounded by the unit
                entry.override = replace(entry.override, state=now_held)
                self._save()
            return None
        if expected.matches(unit):
            confirmed = [read.limited_to(expected)]
            if entry.known != confirmed:
                entry.known = confirmed
                self._save()
            return None
        older = entry.known[:-1]
        if any((s if plan is not None else s.under(None)).matches(unit) for s in older):
            return None
        state = seen.under(plan).limited_to(expected)
        entry.override = Override(state, to_home_wall(now_home).isoformat(), SOURCE_REMOTE)
        self._save()
        return entry.override

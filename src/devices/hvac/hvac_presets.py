"""AC presets: named copies of every AC setting, loaded in one go.

A preset holds the three AC stores as they were saved: the temperature rules
(with solar boost), the schedules, switched-off entries included, and the
solar-boost coordinator. It never holds live readings or ``.env`` values.

* **A load is all or nothing.** :func:`load_preset` writes copies of the presets
  file and the three stores first, and only then puts them all in place.
* **A load can be undone.** It first saves the outgoing settings as the
  automatic :data:`BACKUP_ID` preset; loading that one swaps them back.
* **Loaded and edited are derived,** by comparing a hash of the settings in use
  with the hash of the preset loaded last. One-off entries stay out of the hash:
  they switch themselves off once they ran, which is not an edit of the plan.
* **Every change is recorded** as an ``hvac`` event that carries the settings it
  put in place, so a later analysis knows which plan was running when.

Which units a load switches now is decided by :func:`plan_switches`; writing to
them is :mod:`app.webapp.hvac_preset_load`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from aiomelcloudhome import (
    ATAFanSpeed,
    ATAOperationMode,
    ATAVaneHorizontal,
    ATAVaneVertical,
)

from src import telemetry
from src._atomic_json import atomic_write_bytes, write_together
from src._schedule_store import (
    StoreUnreadableError,
    last_fire,
    read_json,
    save_json,
    switch_off_late_one_offs,
)
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac.hvac_automation import (
    BoostCoordinatorConfig,
    ScheduleEntry,
    TempRule,
)
from src.devices.hvac.melcloud_client import DeviceInfo
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

PRESETS_PATH = CONFIG_DIR / "hvac_presets.json"

#: The automatic copy of the settings the last load replaced.
BACKUP_ID = "before-last-load"
BACKUP_NAME = "Before the last load"
MAX_NAME = 40
#: A few sentences: the page shows it whole, in a box.
MAX_DESCRIPTION = 1000
#: How long after its time a one-off still says where a unit should be. A
#: recurring entry always does: it last ran at most a week ago.
ONE_OFF_REACH = timedelta(days=1)


class PresetNotFoundError(LookupError):
    """No preset has the requested id."""


@dataclass(frozen=True)
class AcSettings:
    """Every AC setting a preset copies, in the stores' own types."""

    rules: Dict[str, TempRule] = field(default_factory=dict)
    schedules: Dict[str, List[ScheduleEntry]] = field(default_factory=dict)
    coordinator: BoostCoordinatorConfig = field(default_factory=BoostCoordinatorConfig)

    def to_json(self) -> Dict[str, Any]:
        """The stored and exported form; :func:`parse_settings` reads it back."""
        return {
            "rules": {uid: asdict(rule) for uid, rule in self.rules.items()},
            "schedules": {
                uid: [asdict(entry) for entry in entries]
                for uid, entries in self.schedules.items()
                if entries
            },
            "boost_coordinator": asdict(self.coordinator),
        }


@dataclass(frozen=True)
class Preset:
    """One named copy of the AC settings."""

    id: str
    name: str
    saved_at: int
    settings: AcSettings
    #: On the automatic copy only: the preset that was loaded when it was made,
    #: so loading the copy also brings that mark back.
    was_loaded: Optional[str] = None
    #: What the preset is for, in the owner's words. Kept out of the settings so
    #: editing it never changes the hash that tells a loaded preset from an edited one.
    description: str = ""

    @property
    def automatic(self) -> bool:
        return self.id == BACKUP_ID


@dataclass(frozen=True)
class PresetStore:
    """The presets file: every preset, and which one was loaded last."""

    presets: Tuple[Preset, ...] = ()
    loaded_id: Optional[str] = None

    def get(self, preset_id: str) -> Preset:
        for preset in self.presets:
            if preset.id == preset_id:
                return preset
        raise PresetNotFoundError(preset_id)

    def find(self, preset_id: Optional[str]) -> Optional[Preset]:
        return next((p for p in self.presets if p.id == preset_id), None)

    def with_preset(self, preset: Preset) -> "PresetStore":
        """The store with ``preset`` in place of the one sharing its id, else added."""
        if self.find(preset.id) is None:
            return replace(self, presets=(*self.presets, preset))
        return replace(
            self, presets=tuple(preset if p.id == preset.id else p for p in self.presets)
        )


# ------------------------------------------------------------- reading a copy
_RULE_FLAGS = ("enabled", "boost_enabled", "early_start_enabled")
_RULE_FIELDS = frozenset(f.name for f in fields(TempRule))
_ENTRY_FIELDS = frozenset(f.name for f in fields(ScheduleEntry))
_ENTRY_CHOICES = {
    "operation_mode": frozenset(m.value for m in ATAOperationMode),
    "fan_speed": frozenset(f.value for f in ATAFanSpeed),
    "vane_vertical_direction": frozenset(v.value for v in ATAVaneVertical),
    "vane_horizontal_direction": frozenset(v.value for v in ATAVaneHorizontal),
}


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{where} must be a number")
    return float(value)


def _section(raw: Dict[str, Any], name: str) -> Dict[str, Any]:
    section = raw.get(name)
    if not isinstance(section, dict):
        raise ValueError(f"{name} is missing or is not an object")
    return section


def _parse_rule(raw: Any, where: str) -> TempRule:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    _check_known(raw, _RULE_FIELDS, where, "rule")
    values: Dict[str, Any] = {}
    for name, value in raw.items():
        if name in _RULE_FLAGS:
            if not isinstance(value, bool):
                raise ValueError(f"{where}.{name} must be true or false")
            values[name] = value
        elif value is None and name != "boost_offset_c":
            values[name] = None
        else:
            values[name] = _number(value, f"{where}.{name}")
    return hvac.rule_from_stored(values)


def _check_known(raw: Dict[str, Any], known: frozenset, where: str, what: str) -> None:
    unknown = sorted(str(name) for name in set(raw) - known)
    if unknown:
        raise ValueError(f"{where}.{unknown[0]} is not a {what} setting")


def _parse_entry(raw: Any, where: str) -> ScheduleEntry:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    # A mistyped "power" would otherwise read as its default, which is on.
    _check_known(raw, _ENTRY_FIELDS, where, "schedule")
    if not isinstance(raw.get("id"), str) or not raw["id"]:
        raise ValueError(f"{where}.id is missing")
    if hvac.schedule_time(raw.get("time")) is None:
        raise ValueError(f"{where}.time must be HH:MM")
    for name in ("enabled", "power"):
        if not isinstance(raw.get(name, True), bool):
            raise ValueError(f"{where}.{name} must be true or false")
    for name in ("set_temperature", "target_temperature"):
        if raw.get(name) is not None:
            _number(raw[name], f"{where}.{name}")
    for name, choices in _ENTRY_CHOICES.items():
        value = raw.get(name)
        if value is not None and not (isinstance(value, str) and value in choices):
            raise ValueError(f"{where}.{name} must be one of {', '.join(sorted(choices))}")
    entry = hvac.clean_schedule_entry(raw, "schedule")
    # The store's cleaner reads a bad date as "every week" and bad days as
    # "every day"; in an import both would switch a unit nobody asked to.
    if raw.get("date") and entry.date is None:
        raise ValueError(f"{where}.date must be YYYY-MM-DD")
    if raw.get("days") is not None and raw["days"] != entry.days:
        raise ValueError(f"{where}.days must be a list of mon to sun")
    return entry


def parse_settings(raw: Any) -> AcSettings:
    """Read a settings export strictly; raises ``ValueError`` naming the field."""
    if not isinstance(raw, dict):
        raise ValueError("the settings must be a JSON object")
    rules = {
        str(uid): _parse_rule(value, f"rules.{uid}")
        for uid, value in _section(raw, "rules").items()
    }
    schedules: Dict[str, List[ScheduleEntry]] = {}
    for uid, items in _section(raw, "schedules").items():
        if not isinstance(items, list):
            raise ValueError(f"schedules.{uid} must be a list")
        entries = [
            _parse_entry(item, f"schedules.{uid}[{index}]") for index, item in enumerate(items)
        ]
        if len({entry.id for entry in entries}) != len(entries):
            raise ValueError(f"schedules.{uid} repeats an id")
        if entries:
            schedules[str(uid)] = entries
    return AcSettings(rules, schedules, _parse_coordinator(_section(raw, "boost_coordinator")))


def _parse_coordinator(raw: Dict[str, Any]) -> BoostCoordinatorConfig:
    # The API's own export adds the interval's lower bound, which is no setting.
    values = {
        f.name: _number(raw.get(f.name), f"boost_coordinator.{f.name}")
        for f in fields(BoostCoordinatorConfig)
    }
    settle = values["settle_interval_s"]
    if settle != int(settle):
        raise ValueError("boost_coordinator.settle_interval_s must be a whole number of seconds")
    coordinator = BoostCoordinatorConfig(**{**values, "settle_interval_s": int(settle)})
    hvac.validate_boost_config(coordinator)
    return coordinator


def _stored_settings(raw: Dict[str, Any]) -> AcSettings:
    """Read a copy this module wrote, as leniently as the live stores are read.

    A preset is what the engine ran, kept as it was. Holding it to the import's
    rules would let one odd value the app once accepted lock every preset away.
    """
    return AcSettings(
        {uid: hvac.rule_from_stored(rule) for uid, rule in raw["rules"].items()},
        {
            uid: [hvac.clean_schedule_entry(entry, "schedule") for entry in entries]
            for uid, entries in raw["schedules"].items()
        },
        BoostCoordinatorConfig(**raw["boost_coordinator"]),
    )


def clean_name(value: Any) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise ValueError("a preset needs a name")
    if len(name) > MAX_NAME:
        raise ValueError(f"a preset name has at most {MAX_NAME} characters")
    return name


def clean_description(value: Any) -> str:
    """The description with its line breaks kept and stray blank space dropped."""
    lines = [" ".join(line.split()) for line in str(value or "").strip().splitlines()]
    text = "\n".join(lines)
    if len(text) > MAX_DESCRIPTION:
        raise ValueError(f"a preset description has at most {MAX_DESCRIPTION} characters")
    return text


# ------------------------------------------------------------- the two stores
def current_settings() -> AcSettings:
    """The settings the engine runs now."""
    return AcSettings(hvac.load_rules(), hvac.load_schedules(), hvac.load_boost_config())


def load_store(path: Optional[Path] = None) -> PresetStore:
    """Every preset on disk; empty when there is no file yet.

    A preset that cannot be read raises :class:`StoreUnreadableError` rather
    than being skipped: the next save would erase it.
    """
    target = path or PRESETS_PATH
    raw = read_json(target, {})
    try:
        presets = tuple(
            Preset(
                id=str(item["id"]),
                name=str(item["name"]),
                saved_at=int(item["saved_at"]),
                settings=_stored_settings(item),
                was_loaded=item.get("was_loaded"),
                description=str(item.get("description") or ""),
            )
            for item in raw.get("presets", [])
        )
        return PresetStore(presets, raw.get("loaded_id"))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise StoreUnreadableError(f"could not read {target}: {exc}") from exc


def save_store(store: PresetStore, path: Optional[Path] = None) -> None:
    save_json(path or PRESETS_PATH, {
        "loaded_id": store.loaded_id,
        "presets": [
            {
                "id": p.id, "name": p.name, "saved_at": p.saved_at,
                "was_loaded": p.was_loaded, "description": p.description,
                **p.settings.to_json(),
            }
            for p in store.presets
        ],
    })


def _comparable(value: Any) -> Any:
    """``value`` with every number as a float, so 18 and 18.0 compare equal."""
    if isinstance(value, dict):
        return {key: _comparable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_comparable(item) for item in value]
    if isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return value


def settings_hash(settings: AcSettings) -> str:
    """A short fingerprint of the plan; one-off entries do not count."""
    recurring = replace(
        settings,
        schedules={
            uid: [entry for entry in entries if not entry.date]
            for uid, entries in settings.schedules.items()
        },
    )
    text = json.dumps(_comparable(recurring.to_json()), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


# -------------------------------------------------------- saving and editing
def _check_free(store: PresetStore, name: str, own_id: Optional[str] = None) -> None:
    for preset in store.presets:
        if preset.id != own_id and preset.name.casefold() == name.casefold():
            raise ValueError(f"a preset named '{preset.name}' already exists")


def create_preset(
    name: Any, settings: Optional[AcSettings] = None, description: Any = None
) -> Preset:
    """Save a new preset: the settings in use, or imported ``settings``."""
    store = load_store()
    clean = clean_name(name)
    _check_free(store, clean)
    preset = Preset(
        id="preset-" + uuid.uuid4().hex[:10],
        name=clean,
        saved_at=int(time.time()),
        settings=settings or current_settings(),
        description=clean_description(description),
    )
    store = store.with_preset(preset)
    if settings is None:  # what is running now is what was just saved
        store = replace(store, loaded_id=preset.id)
    save_store(store)
    return preset


def update_preset(
    preset_id: str,
    *,
    name: Optional[str] = None,
    settings: Optional[AcSettings] = None,
    from_current: bool = False,
    description: Optional[str] = None,
) -> Preset:
    """Rename a preset, describe it, replace its settings, or overwrite it with those in use.

    Replacing the settings keeps the name and the description.
    """
    store = load_store()
    preset = store.get(preset_id)
    if preset.automatic:
        raise ValueError("the automatic copy cannot be changed; load it and save it as a preset")
    if name is not None:
        clean = clean_name(name)
        _check_free(store, clean, preset_id)
        preset = replace(preset, name=clean)
    if description is not None:
        preset = replace(preset, description=clean_description(description))
    if from_current:
        settings = current_settings()
        store = replace(store, loaded_id=preset_id)
    if settings is not None:
        preset = replace(preset, settings=settings, saved_at=int(time.time()))
    save_store(store.with_preset(preset))
    return preset


def delete_preset(preset_id: str) -> None:
    store = load_store()
    store.get(preset_id)
    save_store(replace(
        store,
        presets=tuple(p for p in store.presets if p.id != preset_id),
        loaded_id=None if store.loaded_id == preset_id else store.loaded_id,
    ))


# ------------------------------------------------------------------- loading
@dataclass(frozen=True)
class LoadedPreset:
    """What a load replaced, for the change record."""

    preset: Preset
    hash: str
    previous_hash: str
    previous_name: Optional[str]


def _copy_boost(config: BoostCoordinatorConfig, copy: Path) -> None:
    # The writer keeps the notes it finds in the file, so start from the live one.
    if hvac.BOOST_CONFIG_PATH.exists():
        atomic_write_bytes(copy, hvac.BOOST_CONFIG_PATH.read_bytes())
    hvac.save_boost_config(config, copy)


def load_preset(preset_id: str) -> LoadedPreset:
    """Put a preset's settings in use, keeping the outgoing ones as the automatic copy.

    Never awaits, so the engine, on the same event loop, cannot read old rules
    next to new schedules.
    """
    store = load_store()
    preset = store.get(preset_id)
    outgoing = current_settings()
    previous = store.find(store.loaded_id)
    backup = Preset(
        BACKUP_ID, BACKUP_NAME, int(time.time()), outgoing,
        was_loaded=previous.id if previous else None,
    )
    loaded_id = preset.was_loaded if preset.automatic else preset.id
    incoming = preset.settings
    # A one-off saved with the preset may be long past: it stays listed, off.
    schedules = {
        uid: switch_off_late_one_offs(entries, []) for uid, entries in incoming.schedules.items()
    }
    new_store = replace(store.with_preset(backup), loaded_id=loaded_id)
    writes: List[Tuple[Path, Callable[[Path], None]]] = [
        (hvac.RULES_PATH, lambda copy: hvac.save_rules(incoming.rules, copy)),
        (hvac.SCHEDULES_PATH, lambda copy: hvac.save_schedules(schedules, copy)),
        (PRESETS_PATH, lambda copy: save_store(new_store, copy)),
    ]
    if incoming.coordinator != outgoing.coordinator:
        writes.append((hvac.BOOST_CONFIG_PATH, lambda copy: _copy_boost(incoming.coordinator, copy)))
    write_together(writes)
    logger.info("🗂️ AC preset '%s' loaded", preset.name)
    return LoadedPreset(
        preset=preset,
        hash=settings_hash(incoming),
        previous_hash=settings_hash(outgoing),
        previous_name=previous.name if previous else None,
    )


@dataclass(frozen=True)
class UnitSwitch:
    """One unit whose live state a load changes now."""

    unit: DeviceInfo
    #: ``on``, ``off``, or ``mode`` for a running unit that changes mode.
    action: str
    entry: ScheduleEntry


def due_entry(entries: Sequence[ScheduleEntry], now: datetime) -> Optional[ScheduleEntry]:
    """The entry that says where a unit should be at ``now``: the last one that ran."""
    runs = [
        (run, index, entry)
        for index, entry in enumerate(entries)
        if (run := last_fire(entry, now)) is not None
        and (entry.date is None or now - run <= ONE_OFF_REACH)
    ]
    return max(runs, key=lambda item: item[:2])[2] if runs else None


def plan_switches(
    settings: AcSettings, units: Sequence[DeviceInfo], now: datetime
) -> List[UnitSwitch]:
    """The units that must switch now to be where the plan has them.

    An entry whose time has passed does not fire, so after a load each unit
    takes the state of its most recent past entry. A unit without one, or
    already in that state, is left alone.
    """
    switches: List[UnitSwitch] = []
    for unit in units:
        entry = due_entry(settings.schedules.get(unit.unit_id, []), now)
        if entry is None:
            continue
        if not entry.power:
            action = "off" if unit.power is not False else None
        elif unit.power is not True:
            action = "on"
        else:
            same = entry.operation_mode in (None, unit.operation_mode)
            action = None if same else "mode"
        if action:
            switches.append(UnitSwitch(unit, action, entry))
    return switches


# ------------------------------------------------------------- change record
def _current_or_none() -> Optional[AcSettings]:
    try:
        return current_settings()
    except StoreUnreadableError as exc:
        logger.warning("⚠️ AC settings unreadable, the change is recorded without them: %s", exc)
        return None


@contextmanager
def recorded_edit(what: str, unit_id: Optional[str] = None) -> Iterator[None]:
    """Record the single edit made in the block, when it changed something.

    ``what`` is ``rule``, ``schedule`` or ``coordinator``.
    """
    before = _current_or_none()
    yield
    after = _current_or_none()
    if before is not None and before == after:
        return
    now_in_use: Any = None
    if after is not None:
        now_in_use = {
            "rule": lambda: after.to_json()["rules"].get(unit_id),
            "schedule": lambda: after.to_json()["schedules"].get(unit_id, []),
            "coordinator": lambda: after.to_json()["boost_coordinator"],
        }[what]()
    telemetry.record_event_quietly(
        "hvac", "settings_edit", entity_id=unit_id, source="manual",
        payload={
            "what": what,
            "previous_hash": settings_hash(before) if before else None,
            "hash": settings_hash(after) if after else None,
            "settings": now_in_use,
        },
    )


def record_load(
    loaded: LoadedPreset, switches: Sequence[UnitSwitch], failed: Sequence[str]
) -> None:
    """Record one preset load with the settings it put in use."""
    telemetry.record_event_quietly(
        "hvac", "preset_load", source="manual",
        outcome="error" if failed else "ok",
        severity="warning" if failed else "info",
        payload={
            "preset": loaded.preset.name,
            "hash": loaded.hash,
            "previous_preset": loaded.previous_name,
            "previous_hash": loaded.previous_hash,
            "switched": {s.unit.unit_id: s.action for s in switches},
            "failed": list(failed),
            "settings": loaded.preset.settings.to_json(),
        },
    )

"""The private settings file: which AC unit heats which room, and on which metered circuit."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1


class SettingsError(ValueError):
    """The settings file cannot be used; the message says why."""


@dataclass(frozen=True)
class Unit:
    """One indoor AC unit: its room, the circuit that feeds it and the most it can draw in an hour."""

    unit_id: str
    room: str
    circuit: str
    max_w: float


@dataclass(frozen=True)
class Settings:
    """What the fit needs beyond the geometry."""

    fit_from: date
    units: tuple[Unit, ...]
    assumptions: dict[str, Any]


def load_settings(path: Path, rooms: set[str]) -> Settings:
    """Read and check the file; raises :class:`SettingsError`."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["schema_version"] != SCHEMA_VERSION:
            raise SettingsError(f"{path.name} has schema_version {raw['schema_version']}, expected {SCHEMA_VERSION}")
        units = tuple(Unit(u["unit_id"], u["room"], u["circuit"], float(u["max_w"])) for u in raw["units"])
        settings = Settings(date.fromisoformat(raw["fit_from"]), units, raw.get("assumptions", {}))
    except KeyError as err:
        raise SettingsError(f"{path.name} lacks {err}") from err
    except (TypeError, json.JSONDecodeError) as err:
        raise SettingsError(f"{path.name} could not be read: {err}") from err
    missing = sorted({unit.room for unit in units} - rooms)
    if missing or not units:
        raise SettingsError(f"{path.name}: no such room: {', '.join(missing)}" if missing else f"{path.name} lists no units")
    if len({unit.room for unit in units}) != len(units):
        raise SettingsError(f"{path.name} lists two units in one room")
    return settings

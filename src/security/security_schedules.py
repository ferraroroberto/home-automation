"""Persisted RISCO alarm schedules.

The browser edits a single list of entries. The webapp-owned background task
loads that same list and applies due entries through ``src.security.risco_client``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional

from src._schedule_store import (
    ScheduleCore,
    clean_core,
    clean_entry_list,
    load_entry_list,
    save_entry_list,
    spend_one_off,
    switch_off_late_one_offs,
)
from src.security.risco_client import ACTIONS

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
SCHEDULES_PATH = _CONFIG_DIR / "security_schedules.json"


@dataclass(frozen=True)
class SecurityScheduleEntry(ScheduleCore):
    """One alarm schedule entry: run ``action`` when the shared core says."""

    time: str = "21:00"
    action: str = "arm"


def _clean_action(value: Any) -> str:
    action = str(value or "arm").strip().lower()
    return action if action in ACTIONS else "arm"


def clean_entry(raw: dict, fallback_id: str) -> SecurityScheduleEntry:
    """Coerce untrusted JSON/API data into a schedule entry."""

    return SecurityScheduleEntry(
        **clean_core(raw, fallback_id, "21:00"),
        action=_clean_action(raw.get("action")),
    )


def load_security_schedules(path: Optional[Path] = None) -> List[SecurityScheduleEntry]:
    """Return the persisted alarm schedule list, or ``[]`` if absent."""

    target = Path(path) if path is not None else SCHEDULES_PATH
    return load_entry_list(target, clean_entry, "schedule")


def save_security_schedules(
    entries: List[SecurityScheduleEntry],
    path: Optional[Path] = None,
) -> None:
    """Atomically persist the whole alarm schedule list."""

    target = Path(path) if path is not None else SCHEDULES_PATH
    save_entry_list(target, entries)


def set_security_schedules(raw_entries: List[dict], path: Optional[Path] = None) -> List[SecurityScheduleEntry]:
    """Replace the schedule list with normalized entries and return it.

    A one-off saved after its time is stored switched off.
    """

    entries = switch_off_late_one_offs(
        clean_entry_list(raw_entries, clean_entry, "schedule"), load_security_schedules(path)
    )
    save_security_schedules(entries, path)
    return entries


def spend_security_one_off(fired: SecurityScheduleEntry) -> None:
    """Switch off the one-off ``fired``, unless it changed since it was read."""

    updated = spend_one_off(load_security_schedules(), fired)
    if updated is not None:
        save_security_schedules(updated)

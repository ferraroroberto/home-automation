"""The HVAC engine's side of a manual override: taking one in, holding it, ending it.

The record and the rule for spotting a change made on the remote are
:mod:`src.devices.hvac.hvac_override`; :mod:`app.webapp.automation` owns the loop
and the writes. ``state`` is that module's ``_EngineState``.
"""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Collection, Dict, List, Optional, Tuple

from src import telemetry
from src._schedule_store import StoreUnreadableError
from src.devices.hvac.hvac_automation import (
    ScheduleEntry,
    TempRule,
    load_rules,
    load_schedules,
)
from src.devices.hvac.hvac_override import (
    SOURCE_APP,
    Override,
    UnitState,
    override_ends_at,
)
from src.devices.hvac.hvac_presets import due_entry
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ, to_home_wall

logger = logging.getLogger(__name__)


def is_automated(rule: Optional[TempRule], entries: Collection[ScheduleEntry]) -> bool:
    """Whether a rule or a schedule drives the unit, so a manual change can override it."""
    return bool(rule and rule.enabled) or any(entry.enabled for entry in entries)


def planned_state(entries: Collection[ScheduleEntry], now: datetime) -> Optional[UnitState]:
    """What the schedule wants now of the settings the rule never steers."""
    entry = due_entry(list(entries), now)
    if entry is None:
        return None
    if not entry.power:
        return UnitState(power=False)
    return UnitState(
        power=True,
        fan_speed=entry.fan_speed,
        vane_vertical_direction=entry.vane_vertical_direction,
        vane_horizontal_direction=entry.vane_horizontal_direction,
    )


def record_override(uid: str, kind: str, detail: Dict[str, Any]) -> None:
    logger.info("✋ HVAC %s for %s (%s)", kind.replace("_", " "), uid, detail)
    telemetry.record_event_quietly(
        "hvac", kind, entity_id=uid, source="hvac_automation", payload=detail
    )


def end_override(state: Any, uid: str, reason: str, *, relearn: bool = False) -> bool:
    """Clear the unit's override; False when it had none."""
    if state.overrides.clear(uid, relearn=relearn) is None:
        return False
    record_override(uid, "override_end", {"reason": reason})
    return True


def overridden_now(
    state: Any,
    unit: DeviceInfo,
    rule: Optional[TempRule],
    entries: List[ScheduleEntry],
    now: datetime,
    *,
    judge: bool,
) -> bool:
    """Take in this tick's read and say whether a manual override holds the unit.

    ``judge`` is False while a check may be power-cycling the unit.
    """
    uid = unit.unit_id
    if not is_automated(rule, entries):
        state.overrides.forget(uid)
        return False
    before = state.overrides.active(uid)
    found = state.overrides.observe(
        unit, time.time(), now, plan=planned_state(entries, now), judge=judge
    )
    held = state.overrides.active(uid)
    if found is not None:
        record_override(uid, "override_start", {"source": found.source})
    elif before is not None and held is None:
        record_override(uid, "override_end", {"reason": "restored"})
    if held is None:
        return False
    # An entry that came due with the engine down never fired; it still ends it.
    ends = override_ends_at(held, entries)
    if ends is not None and ends <= to_home_wall(now):
        end_override(state, uid, "schedule_passed", relearn=True)
        return False
    return True


def override_payload(
    state: Any, unit_id: str, entries: Collection[ScheduleEntry]
) -> Optional[Dict[str, Any]]:
    """The unit's manual override for the API, ``None`` when none is in force."""
    held: Optional[Override] = state.overrides.active(unit_id)
    if held is None:
        return None
    ends = override_ends_at(held, list(entries))
    return {
        "source": held.source,
        "since": held.since,
        "until": ends.isoformat() if ends else None,
    }


def _automation_of(unit_id: str) -> Tuple[bool, Optional[UnitState]]:
    """Whether anything drives the unit, and what its schedule wants now."""
    try:
        entries = load_schedules().get(unit_id, [])
        automated = is_automated(load_rules().get(unit_id), entries)
    except StoreUnreadableError as exc:
        logger.warning("⚠️ HVAC rules unreadable, holding the change to %s: %s", unit_id, exc)
        return True, None
    return automated, planned_state(entries, datetime.now(HOME_TZ))


@asynccontextmanager
async def hold_manual_change(
    state: Optional[Any], unit_id: str, **change: Any
) -> AsyncIterator[None]:
    """Wrap a person's write to a unit; ``state`` is ``None`` with the engine off.

    The override is in force before the write, so a tick already running cannot
    write over it, and is dropped again when the write fails.
    """
    change = {name: value for name, value in change.items() if value is not None}
    automated, plan = _automation_of(unit_id) if state is not None else (False, None)
    if not automated or not state.overrides.departs(unit_id, change, plan):
        yield
        return
    before = state.overrides.active(unit_id)
    held = state.overrides.hold(unit_id, change, plan=plan, now=datetime.now(HOME_TZ))
    try:
        async with state.overrides.lock(unit_id):
            yield
    except BaseException:
        state.overrides.restore(unit_id, held, before)
        raise
    # Again, now that it landed: a schedule firing meanwhile may have cleared it.
    if state.overrides.hold(unit_id, change, plan=plan, now=datetime.now(HOME_TZ)):
        record_override(unit_id, "override_start", {"source": SOURCE_APP})
    elif before is not None:
        record_override(unit_id, "override_end", {"reason": "restored"})

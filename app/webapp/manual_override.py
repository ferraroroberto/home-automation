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
from typing import Any, AsyncIterator, Collection, Dict, List, Optional

from src import telemetry
from src._schedule_store import StoreUnreadableError
from src.devices.hvac.hvac_automation import (
    ScheduleEntry,
    TempRule,
    load_rules,
    load_schedules,
)
from src.devices.hvac.hvac_override import SOURCE_APP, Override, override_ends_at
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ, to_home_wall

logger = logging.getLogger(__name__)


def is_automated(rule: Optional[TempRule], entries: Collection[ScheduleEntry]) -> bool:
    """Whether a rule or a schedule drives the unit, so a manual change can override it."""
    return bool(rule and rule.enabled) or any(entry.enabled for entry in entries)


def _record_override(uid: str, kind: str, detail: Dict[str, Any]) -> None:
    logger.info("✋ HVAC %s for %s (%s)", kind.replace("_", " "), uid, detail)
    telemetry.record_event_quietly(
        "hvac", kind, entity_id=uid, source="hvac_automation", payload=detail
    )


def end_override(state: Any, uid: str, reason: str) -> bool:
    """Clear the unit's override; False when it had none."""
    if state.overrides.clear(uid, relearn=reason == "resume") is None:
        return False
    _record_override(uid, "override_end", {"reason": reason})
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
    found = state.overrides.observe(unit, time.time(), now, judge=judge)
    if found is not None:
        _record_override(uid, "override_start", {"source": found.source})
    held = state.overrides.active(uid)
    if held is None:
        return False
    # An entry that came due with the engine down never fired; it still ends it.
    ends = override_ends_at(held, entries)
    if ends is not None and ends <= to_home_wall(now):
        end_override(state, uid, "schedule_passed")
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


def _overrides_the_plan(
    state: Any,
    unit_id: str,
    set_temperature: Optional[float],
    operation_mode: Optional[str],
) -> bool:
    """Whether this change departs from what the engine has the unit doing.

    Home Assistant and the voice assistant send the mode with every power-on; a
    mode the unit is already in is not a change.
    """
    if set_temperature is None and (
        operation_mode is None or operation_mode == state.overrides.expected_mode(unit_id)
    ):
        return False
    try:
        return is_automated(load_rules().get(unit_id), load_schedules().get(unit_id, []))
    except StoreUnreadableError as exc:
        logger.warning("⚠️ HVAC rules unreadable, holding the change to %s: %s", unit_id, exc)
        return True


@asynccontextmanager
async def hold_manual_change(
    state: Optional[Any],
    unit_id: str,
    *,
    set_temperature: Optional[float] = None,
    operation_mode: Optional[str] = None,
    **_unsteered: Any,
) -> AsyncIterator[None]:
    """Wrap a person's write to a unit; ``state`` is ``None`` with the engine off.

    The override is in force before the write, so a tick already running cannot
    write over it, and is dropped again when the write fails. Power, fan and
    vane changes override nothing: the rule does not steer them.
    """
    if state is None or not _overrides_the_plan(state, unit_id, set_temperature, operation_mode):
        yield
        return
    change = {"set_temperature": set_temperature, "operation_mode": operation_mode}
    before = state.overrides.active(unit_id)
    held = state.overrides.hold(unit_id, **change, now=datetime.now(HOME_TZ))
    try:
        async with state.overrides.lock(unit_id):
            yield
    except BaseException:
        state.overrides.restore(unit_id, held, before)
        raise
    # Again, now that it landed: a schedule firing meanwhile may have cleared it.
    state.overrides.hold(unit_id, **change, now=datetime.now(HOME_TZ))
    _record_override(unit_id, "override_start", {"source": SOURCE_APP})

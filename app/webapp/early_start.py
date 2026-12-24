"""The HVAC engine's early starts (Solar turn on): who may start, and the start itself.

The rule is :mod:`src.devices.hvac.hvac_early_start`; the boost coordinator in
:mod:`app.webapp.automation` picks which candidate goes, and passes in the two
MELCloud writes. ``state`` is that module's ``_EngineState``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Sequence

from app.webapp.boost_transitions import Steerable, set_boost
from src import telemetry
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule, target_for_mode
from src.devices.hvac.hvac_early_start import early_start_entry
from src.devices.hvac.melcloud_client import DeviceInfo

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EarlyStart:
    """An off unit that may start now, ahead of its scheduled ``entry``."""

    unit: DeviceInfo
    rule: TempRule
    entry: ScheduleEntry
    average_w: float
    #: The home-zone date (``YYYY-MM-DD``) this start spends.
    day: str


def _record_early_start(
    state: Any, start: EarlyStart, now_monotonic: float, as_of: Optional[str]
) -> None:
    """Log one early start and restart the settle timer, boost or no boost."""
    state.last_boost_change = now_monotonic
    state.last_boost_as_of = as_of
    telemetry.record_event_quietly(
        "hvac", "early_start", entity_id=start.unit.unit_id, source="hvac_automation",
        payload={
            "unit": start.unit.name,
            "avg_surplus_w": round(start.average_w),
            "scheduled_time": start.entry.time,
            "schedule_id": start.entry.id,
        },
    )
    logger.info(
        "☀️ Solar turn on: '%s' started early (surplus averaged %.0fW), ahead of its %s schedule",
        start.unit.name, start.average_w, start.entry.time,
    )


def _mid_power_cycle(state: Any, uid: str) -> bool:
    """A check or recovery is running: the unit may be off between an off and an on."""
    tasks = (state.verify_tasks.get(uid), state.idle_tasks.get(uid))
    return any(task is not None and not task.done() for task in tasks)


def early_start_for(
    state: Any,
    unit: DeviceInfo,
    rule: Optional[TempRule],
    entries: Sequence[ScheduleEntry],
    now: datetime,
    monotonic: float,
    *,
    surplus_on_w: float,
) -> Optional[EarlyStart]:
    """This unit's early start if it is a candidate now, else ``None``."""
    uid = unit.unit_id
    if _mid_power_cycle(state, uid):
        return None
    average = state.surplus.value(monotonic)
    day = now.date().isoformat()
    entry = early_start_entry(
        unit=unit,
        rule=rule,
        entries=entries,
        now=now,
        average_surplus_w=average,
        surplus_on_w=surplus_on_w,
        started_today=state.early_latch.fired(uid, day),
    )
    if entry is None or rule is None or average is None:
        return None
    return EarlyStart(unit=unit, rule=rule, entry=entry, average_w=average, day=day)


async def start_early(
    state: Any,
    start: EarlyStart,
    *,
    write_profile: Callable[[str, ScheduleEntry], Awaitable[Any]],
    write_transition: Callable[[Steerable], Awaitable[None]],
    surplus_w: Optional[float],
    reason: str,
    as_of: Optional[str],
    monotonic: float,
) -> None:
    """Switch one unit on with its scheduled profile, then boost it if it has boost on.

    Not handed to the schedule check: that one power-cycles a unit that does
    not follow, and an early start never sends a power-off. The scheduled entry
    still fires at its own time and is checked then.
    """
    unit, entry = start.unit, start.entry
    uid = unit.unit_id
    try:
        await write_profile(uid, entry)
    except Exception as exc:  # noqa: BLE001 — never kill the loop; retried next tick
        logger.warning("⚠️ Early start failed for %s: %s", uid, exc)
        return
    state.early_latch.mark(uid, start.day)
    _record_early_start(state, start, monotonic, as_of)
    state.last_adjust[uid] = monotonic

    mode = entry.operation_mode or unit.operation_mode
    target = target_for_mode(start.rule, mode)
    if not start.rule.boost_enabled or target is None:
        return
    set_boost(
        state, uid, unit.name, True, monotonic,
        surplus_w=surplus_w, reason=reason, as_of=as_of,
    )
    setpoint = unit.set_temperature if entry.set_temperature is None else entry.set_temperature
    started = replace(unit, power=True, operation_mode=mode, set_temperature=setpoint)
    await write_transition(Steerable(unit=started, rule=start.rule, target=target))

"""Solar-boost transition bookkeeping for the HVAC engine.

Flipping a unit's boost flag, the admission order and settle stamps that go
with it, and the activity-feed events for transitions and held admissions.
Split from :mod:`app.webapp.automation`, which owns the loop and the MELCloud
writes; ``state`` is that module's ``_EngineState``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

from src import telemetry
from src.devices.hvac.hvac_automation import TempRule
from src.devices.hvac.melcloud_client import DeviceInfo

logger = logging.getLogger(__name__)


def set_boost(
    state: Any,
    uid: str,
    unit_name: str,
    active: bool,
    now_monotonic: float,
    surplus_w: Optional[float] = None,
    reason: Optional[str] = None,
    as_of: Optional[str] = None,
) -> None:
    """Update one unit's boost flag; logs to the activity feed on transitions only.

    The single place ``boost_order`` (admission order, for LIFO shedding) and the
    settle-timer stamps are maintained. **Any** change to the boosted set
    restarts the settle timer, including an involuntary clear (a unit powered off
    or its rule disabled): the fleet's draw just changed, so the next surplus
    reading has to be given time to reflect that before anything else moves.
    """
    was_active = state.boost_active.get(uid, False)
    state.boost_active[uid] = active
    if active == was_active:
        return
    state.last_boost_change = now_monotonic
    state.last_boost_as_of = as_of
    if active:
        state.boost_since[uid] = now_monotonic
        if uid not in state.boost_order:
            state.boost_order.append(uid)
        telemetry.record_event_quietly(
            "hvac", "boost_start", entity_id=uid, source="hvac_automation",
            payload={"pv_surplus_w": surplus_w, "reason": reason},
        )
        logger.info(
            "☀️ Solar boost started for '%s' (surplus %sW%s)",
            unit_name, surplus_w, f", {reason}" if reason else "",
        )
    else:
        state.boost_since.pop(uid, None)
        state.boost_shed_at[uid] = now_monotonic
        if uid in state.boost_order:
            state.boost_order.remove(uid)
        telemetry.record_event_quietly(
            "hvac", "boost_stop", entity_id=uid, source="hvac_automation",
            payload={"pv_surplus_w": surplus_w, "reason": reason},
        )
        logger.info(
            "☀️ Solar boost stopped for '%s'%s", unit_name, f" ({reason})" if reason else ""
        )


@dataclass
class Steerable:
    """A unit that passed this tick's eligibility checks (on, steerable, ruled)."""

    unit: DeviceInfo
    rule: TempRule
    target: float


def log_boost_hold(
    state: Any,
    decision,
    surplus_w: Optional[float],
    by_uid: Dict[str, Steerable],
    monotonic: Optional[float] = None,
    dwell_s: int = 0,
) -> None:
    """Record a ``held_margin`` or ``held_dwell`` episode once, not once per tick.

    A hold is not a state transition, and the engine re-evaluates every
    ``poll_interval_s`` — logging it per evaluation would bury the activity feed
    under one event a minute. Edge-triggered: one event per contiguous hold
    episode, re-armed as soon as any other decision is taken (or a different
    candidate becomes the blocked one).
    """
    if decision.reason not in ("held_margin", "held_dwell") or not decision.held:
        state.boost_hold_logged = None
        return
    uid = decision.held[0]
    key = (decision.reason, uid)
    if state.boost_hold_logged == key:
        return
    state.boost_hold_logged = key
    telemetry.record_event_quietly(
        "hvac", "boost_hold", entity_id=uid, source="hvac_automation",
        payload={"pv_surplus_w": surplus_w, "reason": decision.reason},
    )
    item = by_uid.get(uid)
    name = item.unit.name if item else uid
    if decision.reason == "held_dwell":
        shed_at = state.boost_shed_at.get(uid)
        ago = None if shed_at is None or monotonic is None else int(monotonic - shed_at)
        logger.info(
            "☀️ Solar boost re-admission held for '%s' — shed %ss ago, dwell %ds "
            "(surplus %sW)",
            name, ago, dwell_s, surplus_w,
        )
        return
    logger.info(
        "☀️ Solar boost held for '%s' — surplus %sW is under the entry threshold "
        "plus admission margin",
        name, surplus_w,
    )

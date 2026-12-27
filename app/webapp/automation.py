"""Background HVAC automation engine — owned by the webapp (uvicorn) lifecycle.

A single asyncio task started in the FastAPI lifespan (mirrors
:mod:`app.webapp.sampler`), so it lives and dies with the webapp process the
tray owns — no separate daemon. Every ``poll_interval_s`` it reads every unit's
live state once and, per unit:

* **Schedule entries** — if the unit has enabled entries whose daily ``HH:MM``
  just came due (edge-triggered, once per local day per entry, within a short
  grace window so a midday restart does not replay the morning profile), apply
  each entry once. Power-off entries send only ``power=False``; power-on entries
  can apply the full profile (mode, setpoint, fan, vanes).
* **Rule** — if the unit is **on** and its current mode is steerable, nudge the
  unit's setpoint one step toward the rule's desired *room* target, but no more
  often than ``adjust_interval_s`` (the room responds slowly; over-nudging would
  overshoot). The rule never touches power — see :mod:`src.devices.hvac.hvac_automation`.
* **Solar-boost coordinator** — one fleet-wide decision per tick between
  the two per-unit passes above: at most one unit is admitted to (or shed from)
  boost per settle interval, measuring real surplus in between, and the
  admission/shed transition commands the unit's setpoint immediately instead of
  waiting out the throttle. Without it every eligible unit reacted to the same
  surplus reading in the same tick, which oscillates rather than controls.
* **Solar turn on** — an off unit whose schedule starts it within two hours
  may start early on sustained surplus. It queues for the same admission as a
  boost and is never switched off for lack of surplus
  (:mod:`src.devices.hvac.hvac_early_start`).
* **Schedule verification** — after each schedule fire, a background task
  watches the unit's own fan readback, power-cycles a unit that did not
  follow, and tells the owner when a cycle starts and how the check ended
  (:mod:`src.devices.hvac.hvac_verify`).
* **Idle detection** — outside those checks, a unit that reads on but whose
  own fan stays off while the room does not close in on the setpoint is
  flagged and power-cycled once, with the owner told both ends; the rule stops
  steering it while flagged (:mod:`src.devices.hvac.hvac_idle`).
* **Manual override** — a setpoint or mode a person changed, in the app or on
  the unit's remote, is left alone until the unit's next schedule entry or
  Resume (:mod:`src.devices.hvac.hvac_override`). Every engine write goes
  through :func:`_engine_write`, which enforces it.

The pure decision lives in :mod:`src.devices.hvac.hvac_automation`; this module only owns the
loop, the timing/edge state, and the MELCloud reads/writes. Gated by
``HVAC_AUTOMATION_ENABLED`` (``.env``) so the e2e suite and dev runs never drive
real units. Never lets a per-unit error kill the loop (sampler pattern).
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import Any, AsyncContextManager, AsyncIterator, Collection, Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv

from app.webapp import read_snapshot
from app.webapp._env import _env_bool, _env_float, _env_int
from app.webapp._task_loop import run_loop, spawn_background_task
from app.webapp.boost_transitions import Steerable, log_boost_hold, set_boost
from app.webapp.early_start import EarlyStart, early_start_for, start_early
from app.webapp.manual_override import (
    end_override,
    hold_manual_change,
    override_payload,
    overridden_now,
)
from src import telemetry
from src._schedule_store import (
    DailyFireLatch,
    FireLatchPolicy,
    due_occurrence,
    run_due_entries,
)
from src.devices.hvac.display_names import load_display_names
from src.devices.hvac.hvac_automation import (
    ScheduleEntry,
    TempRule,
    boosted_target,
    load_boost_config,
    load_rules,
    load_schedules,
    next_boost_admission,
    next_boost_state,
    next_setpoint,
    spend_unit_one_off,
    target_for_mode,
    transition_setpoint,
)
from src.devices.hvac.hvac_early_start import (
    EARLY_START_LATCH_POLICY,
    SurplusAverage,
)
from src.devices.hvac.hvac_idle import (
    IdleConfig,
    IdleTracker,
    load_idle_config,
    recover_idle_unit,
)
from src.devices.hvac.hvac_override import OverrideTracker
from src.devices.hvac.hvac_verify import (
    PendingVerifications,
    Request,
    VerifyConfig,
    load_verify_config,
    verify_schedule_fire,
)
from src.devices.hvac.melcloud_client import DeviceInfo, fetch_devices, set_device_state
from src.energy.solar.huawei_client import fetch_energy_state
from src.local_time import HOME_TZ
from src.notify_config import build_alarm_notifier, notify_best_effort

logger = logging.getLogger(__name__)

_DEFAULT_RANGE = (16.0, 31.0)


async def fetch_units() -> List[DeviceInfo]:
    """Read every unit through the ``/api/units`` snapshot.

    The engine reads MELCloud every minute regardless, so the same fetch keeps
    the endpoint's snapshot fresh and a phone opening the app is answered from
    memory instead of paying a ~1.5 s login of its own.
    """
    return await read_snapshot.refresh("units", fetch_devices)


async def _write_unit(unit_id: str, **kwargs: Any) -> DeviceInfo:
    """Write one unit, then mark the ``/api/units`` snapshot dirty.

    Marked even when the write raises, since it may have half-applied; the
    next read refetches rather than serving the pre-write state.
    """
    try:
        return await set_device_state(unit_id, **kwargs)
    finally:
        read_snapshot.invalidate("units")


@dataclass(frozen=True)
class AutomationConfig:
    """Engine knobs, loaded from ``.env`` (all optional)."""

    enabled: bool = True
    poll_interval_s: int = 60
    adjust_interval_s: int = 900  # 15 min between setpoint nudges per unit
    buffer_c: float = 0.5
    # Solar-surplus boost — hysteresis band + debounce, see
    # src.devices.hvac.hvac_automation.next_boost_state.
    boost_surplus_on_w: float = 1500.0
    boost_surplus_off_w: float = 500.0
    boost_min_duration_s: int = 1800  # 30 min
    # A shed unit waits this long before it can be admitted again, so a unit
    # whose own draw causes the deficit is not swung 22 → 18 → 22 °C every few
    # minutes. Six settle intervals: long enough for the sun to settle.
    boost_readmit_dwell_s: int = 1800
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    idle: IdleConfig = field(default_factory=IdleConfig)

    @property
    def fire_grace_s(self) -> int:
        """How long after a schedule's HH:MM it may still fire (catch-up window).

        Two poll cycles or two minutes, whichever is larger — long enough that a
        tick landing just past the minute still fires, short enough that a
        restart hours later does not replay a stale morning schedule.
        """
        return max(120, self.poll_interval_s * 2)


def load_automation_config() -> AutomationConfig:
    """Read the automation knobs from ``.env`` (graceful defaults)."""
    load_dotenv(override=True)
    return AutomationConfig(
        enabled=_env_bool("HVAC_AUTOMATION_ENABLED", True),
        poll_interval_s=max(10, _env_int("HVAC_POLL_INTERVAL_S", 60)),
        adjust_interval_s=max(60, _env_int("HVAC_ADJUST_INTERVAL_S", 900)),
        buffer_c=max(0.0, _env_float("HVAC_BUFFER_C", 0.5)),
        boost_surplus_on_w=max(0.0, _env_float("HVAC_BOOST_SURPLUS_ON_W", 1500.0)),
        boost_surplus_off_w=max(0.0, _env_float("HVAC_BOOST_SURPLUS_OFF_W", 500.0)),
        boost_min_duration_s=max(0, _env_int("HVAC_BOOST_MIN_DURATION_S", 1800)),
        boost_readmit_dwell_s=max(0, _env_int("HVAC_BOOST_READMIT_DWELL_S", 1800)),
        verify=load_verify_config(),
        idle=load_idle_config(),
    )


def _mode_range(unit: DeviceInfo) -> tuple[float, float]:
    """The (min, max) setpoint range for the unit's current mode."""
    rng = unit.temp_ranges.get(unit.operation_mode or "")
    if rng and len(rng) == 2:
        return float(rng[0]), float(rng[1])
    return _DEFAULT_RANGE


def _schedule_profile(sched) -> Dict[str, Any]:
    """The ``set_device_state`` kwargs one schedule entry writes."""
    if sched.power is False:
        return {"power": False}
    return {
        "power": True,
        "operation_mode": sched.operation_mode,
        "set_temperature": sched.set_temperature,
        "fan_speed": sched.fan_speed,
        "vane_vertical_direction": sched.vane_vertical_direction,
        "vane_horizontal_direction": sched.vane_horizontal_direction,
    }


async def _engine_write(
    state: "_EngineState", uid: str, *, steering: bool = False, **kwargs: Any
) -> None:
    """Every write the engine makes: never undoes a manual override.

    A ``steering`` write is dropped while one holds; any other (restarting a
    stuck unit) goes out with the person's own mode and setpoint.
    """
    async with state.overrides.lock(uid):
        held = state.overrides.active(uid)
        if held is not None:
            if steering:
                logger.info("✋ Setpoint write to %s dropped: overridden meanwhile", uid)
                return
            kwargs = held.applied_to(kwargs)
        state.overrides.engine_wrote(uid, kwargs, time.time())
        try:
            await _write_unit(uid, **kwargs)
        finally:
            state.overrides.touch(uid, time.time())


async def _write_profile(state: "_EngineState", uid: str, sched: ScheduleEntry) -> None:
    await _engine_write(state, uid, **_schedule_profile(sched))


async def _apply_schedule(state: "_EngineState", unit: DeviceInfo, sched) -> None:
    """Write one schedule entry to one unit; it ends any manual override."""
    end_override(state, unit.unit_id, "schedule")
    logger.info("⏰ Applying schedule to '%s' (%s, %s)", unit.name, sched.time, sched.id)
    await _write_profile(state, unit.unit_id, sched)


def _owner_name(unit: DeviceInfo) -> str:
    """The unit's name as the app shows it, so an alert names the room the owner knows."""
    try:
        return load_display_names().get(unit.unit_id) or unit.name
    except Exception as exc:  # noqa: BLE001 — a bad names file never costs the check
        logger.warning("⚠️ HVAC display names unreadable, alerting with '%s': %s", unit.name, exc)
        return unit.name


async def _notify_verify(text: str) -> None:
    await notify_best_effort(
        text, label="HVAC schedule verify", notifier_factory=build_alarm_notifier
    )


def _start_verification(
    config: AutomationConfig, state: "_EngineState", unit: DeviceInfo, sched
) -> None:
    """Watch a just-fired schedule in the background, so the tick never waits.

    A newer fire on the same unit replaces any check still running for it:
    the older request is no longer what the unit is meant to be doing.
    """
    if not config.verify.enabled:
        return
    try:
        request = Request(
            unit_id=unit.unit_id,
            unit_name=_owner_name(unit),
            sched_time=sched.time,
            profile=_schedule_profile(sched),
        )
    except Exception as exc:  # noqa: BLE001 — a verify setup error never costs the tick
        logger.warning("⚠️ HVAC verify not started for %s: %s", unit.unit_id, exc)
        return
    fired_at = time.time()
    state.pending.add(request, fired_at)
    _spawn_verification(config, state, request, fired_at)


def _spawn_verification(
    config: AutomationConfig, state: "_EngineState", request: Request, fired_at: float
) -> None:
    """Run one fire's check in the background, replacing any older one on the unit."""
    previous = state.verify_tasks.pop(request.unit_id, None)
    if previous is not None and not previous.done():
        previous.cancel()
    state.verify_tasks[request.unit_id] = spawn_background_task(
        _verify_then_clear(config, state, request, fired_at),
        name=f"hvac-verify-{request.unit_id}",
    )


async def _verify_then_clear(
    config: AutomationConfig, state: "_EngineState", request: Request, fired_at: float
) -> None:
    """Verify, then drop the persisted entry.

    A cancelled check (shutdown, or a newer fire) skips the drop on purpose:
    its entry is what lets the next engine start resume it.
    """
    try:
        await verify_schedule_fire(
            request,
            config.verify,
            fetch=fetch_units,
            write=partial(_engine_write, state),
            sleep=asyncio.sleep,
            notify=_notify_verify,
            record=telemetry.record_event,
        )
    except Exception as exc:  # noqa: BLE001 — a crashed check must not be resumed forever
        logger.warning("⚠️ HVAC verify for '%s' crashed: %s", request.unit_name, exc)
    state.pending.done(request.unit_id, fired_at)


async def _notify_idle_unit(text: str) -> None:
    await notify_best_effort(text, label="HVAC idle", notifier_factory=build_alarm_notifier)


def _verify_running(state: "_EngineState", uid: str) -> bool:
    task = state.verify_tasks.get(uid)
    return task is not None and not task.done()


def _idle_recovery_running(state: "_EngineState", uid: str) -> bool:
    task = state.idle_tasks.get(uid)
    return task is not None and not task.done()


def _watch_idle(
    config: AutomationConfig, state: "_EngineState", unit: DeviceInfo, monotonic: float
) -> None:
    """Feed this tick's read to the idle detector; act in the background on a new flag.

    A unit whose schedule check is still running is that check's to judge, so
    its idle episode starts only once the check is over.
    """
    uid = unit.unit_id
    if not config.idle.enabled:
        return
    if _verify_running(state, uid):
        state.idle.reset(uid)
        return
    if _idle_recovery_running(state, uid):
        # Its own power cycle reads as off for a moment; judging that read
        # would drop the flag and let the same stuck unit be cycled again.
        return
    if not state.idle.observe(unit, monotonic, config.idle):
        return
    state.idle_tasks[uid] = spawn_background_task(
        _recover_idle(config, state, replace(unit, name=_owner_name(unit))),
        name=f"hvac-idle-{uid}",
    )


async def _recover_idle(
    config: AutomationConfig, state: "_EngineState", unit: DeviceInfo
) -> None:
    try:
        await recover_idle_unit(
            unit,
            config.verify,
            fetch=fetch_units,
            write=partial(_engine_write, state),
            sleep=asyncio.sleep,
            notify=_notify_idle_unit,
            record=telemetry.record_event,
        )
    except Exception as exc:  # noqa: BLE001 — a crashed recovery never costs the engine
        logger.warning("⚠️ HVAC idle recovery for '%s' crashed: %s", unit.name, exc)


def _resume_verifications(config: AutomationConfig, state: "_EngineState") -> None:
    """Restart the checks a previous process left open, so a restart costs no alert."""
    if not config.verify.enabled:
        return
    try:
        open_checks = state.pending.resumable(time.time(), config.verify.resume_max_age_s)
    except Exception as exc:  # noqa: BLE001 — a bad record never blocks the engine start
        logger.warning("⚠️ HVAC pending verifications not resumed: %s", exc)
        return
    for request, fired_at in open_checks:
        logger.info(
            "🔁 Resuming HVAC verify for '%s' (%s schedule, fired %.0f min ago) after a restart",
            request.unit_name, request.sched_time, (time.time() - fired_at) / 60,
        )
        _spawn_verification(config, state, request, fired_at)


# A failed apply retries on the next poll inside the grace window; only a
# successful apply spends the day.
FIRE_LATCH_POLICY = FireLatchPolicy(
    name="HVAC schedule", file_name="hvac_schedule_last_fire.json", window="grace"
)


async def _write_transition_setpoint(
    config: AutomationConfig,
    state: "_EngineState",
    item: Steerable,
    *,
    boosted: bool,
    monotonic: float,
) -> None:
    """Command the unit's setpoint *now*, on a boost admission/shed.

    Bypasses the ``adjust_interval_s`` throttle for this one write and computes
    the setpoint straight from the (un)boosted target instead of one step from
    the current one — see :func:`src.devices.hvac.hvac_automation.transition_setpoint` for
    why the sequencer is unsound without it. Still clamped by ``_mode_range``,
    and still a **setpoint write only**. The coordinator's one power write is
    the early start's switch-on, so it never cycles the compressor.
    """
    unit = item.unit
    target = boosted_target(
        operation_mode=unit.operation_mode,
        target=item.target,
        boost_offset_c=item.rule.boost_offset_c,
        is_boosting=boosted,
    )
    tmin, tmax = _mode_range(unit)
    new = transition_setpoint(
        operation_mode=unit.operation_mode,
        room_temperature=unit.room_temperature,
        set_temperature=unit.set_temperature,
        target=target,
        buffer=config.buffer_c,
        tmin=tmin,
        tmax=tmax,
    )
    # Restart the steady-state cadence from the transition either way: a hold
    # means the unit is already where the transition wants it, so re-checking it
    # on the very next poll would be noise.
    state.last_adjust[unit.unit_id] = monotonic
    if new is None:
        return
    try:
        logger.info(
            "☀️ '%s' %s → immediate setpoint %.1f→%.1f (target %.1f)",
            unit.name, "boost admitted" if boosted else "boost shed",
            unit.set_temperature, new, target,
        )
        await _engine_write(state, unit.unit_id, steering=True, set_temperature=new)
    except Exception as exc:  # noqa: BLE001 — never kill the loop
        logger.warning("⚠️ Boost transition write failed for %s: %s", unit.unit_id, exc)


async def _coordinate_boost(
    config: AutomationConfig,
    state: "_EngineState",
    steerable: List[Steerable],
    surplus_w: Optional[float],
    as_of: Optional[str],
    monotonic: float,
    early: Optional[Dict[str, EarlyStart]] = None,
) -> None:
    """Sequence boost across the fleet: at most one admission or shed per tick.

    Per-unit hysteresis (:func:`next_boost_state`) only says whether a unit
    *wants* boost; :func:`next_boost_admission` decides who actually gets it now.
    The coordinator knobs are re-read here every tick so an Energy-tab edit is
    live without a tray restart. ``early`` holds the off units that may start
    early; each queues like a unit that wants boost.
    """
    early = early or {}
    by_uid: Dict[str, Steerable] = {}
    wants: Dict[str, bool] = {}
    for item in steerable:
        if not item.rule.boost_enabled:
            continue
        uid = item.unit.unit_id
        by_uid[uid] = item
        wants[uid] = next_boost_state(
            currently_boosting=state.boost_active.get(uid, False),
            boosting_since=state.boost_since.get(uid),
            pv_surplus_w=surplus_w,
            now_monotonic=monotonic,
            surplus_on_w=config.boost_surplus_on_w,
            surplus_off_w=config.boost_surplus_off_w,
            min_duration_s=config.boost_min_duration_s,
        )
    wants.update(dict.fromkeys(early, True))

    # No decision to make: a boost-free install never re-reads the coordinator file.
    if not wants and not state.boost_order:
        state.boost_hold_logged = None
        return

    coord = load_boost_config()
    # Logged from here rather than from the loop's start message —
    # this is the first place the file is actually read, and a read here is
    # retried by the tick loop instead of killing the task on the way in.
    if state.boost_settle_logged != coord.settle_interval_s:
        state.boost_settle_logged = coord.settle_interval_s
        logger.info("🤖 HVAC boost settle interval: %ds", coord.settle_interval_s)
    decision = next_boost_admission(
        wants_boost=wants,
        # A unit that vanished from MELCloud's list this tick is not a unit we
        # can still steer, so it never holds up the queue.
        admitted_order=[uid for uid in state.boost_order if uid in by_uid],
        pv_surplus_w=surplus_w,
        now_monotonic=monotonic,
        last_change_monotonic=state.last_boost_change,
        last_change_as_of=state.last_boost_as_of,
        energy_as_of=as_of,
        surplus_on_w=config.boost_surplus_on_w,
        config=coord,
        shed_monotonic=state.boost_shed_at,
        readmit_dwell_s=config.boost_readmit_dwell_s,
    )

    for uid in decision.shed:
        item = by_uid.get(uid)
        if item is None:
            continue
        set_boost(
            state, uid, item.unit.name, False, monotonic,
            surplus_w=surplus_w, reason=decision.reason, as_of=as_of,
        )
        await _write_transition_setpoint(
            config, state, item, boosted=False, monotonic=monotonic
        )

    if decision.admit in early:
        await start_early(
            state, early[decision.admit],
            write_profile=partial(_write_profile, state),
            write_transition=partial(
                _write_transition_setpoint, config, state, boosted=True, monotonic=monotonic
            ),
            surplus_w=surplus_w, reason=decision.reason, as_of=as_of, monotonic=monotonic,
        )
    elif decision.admit is not None:
        item = by_uid[decision.admit]
        set_boost(
            state, decision.admit, item.unit.name, True, monotonic,
            surplus_w=surplus_w, reason=decision.reason, as_of=as_of,
        )
        await _write_transition_setpoint(
            config, state, item, boosted=True, monotonic=monotonic
        )

    log_boost_hold(
        state, decision, surplus_w,
        {uid: item.unit.name for uid, item in {**by_uid, **early}.items()},
        monotonic=monotonic, dwell_s=config.boost_readmit_dwell_s,
    )


def _latch_key(uid: str, sched: ScheduleEntry) -> str:
    return f"{uid}:{sched.id}"


async def _fire_due_schedules(
    config: AutomationConfig,
    state: "_EngineState",
    unit: DeviceInfo,
    entries: List[Any],
    now: datetime,
    monotonic: float,
) -> bool:
    """Apply the unit's entries that just came due, once per run each.

    True when at least one was applied, so the caller skips a same-tick nudge.
    """
    uid = unit.unit_id
    fired = await run_due_entries(
        entries,
        now,
        state.latch,
        config.fire_grace_s,
        fire=lambda sched: _apply_schedule(state, unit, sched),
        spend=lambda sched: spend_unit_one_off(uid, sched),
        key=lambda sched: _latch_key(uid, sched),
    )
    for sched in fired:
        state.last_adjust[uid] = monotonic
        _start_verification(config, state, unit, sched)
    return bool(fired)


def _not_steerable(
    state: "_EngineState",
    unit: DeviceInfo,
    rule: Optional[TempRule],
    target: Optional[float],
    overridden: bool,
) -> Optional[str]:
    """Why the rule leaves this unit alone this tick, ``None`` when it steers it."""
    if rule is None or not rule.enabled or unit.power is not True:
        return "rule_inactive"
    if overridden:
        return "override"
    if state.idle.is_flagged(unit.unit_id):
        # Raising the setpoint of a unit that is not running only widens
        # the jump once it starts; it is left alone until it runs again.
        return "idle"
    return "no_target" if target is None else None


async def _tick(config: AutomationConfig, state: "_EngineState") -> None:
    """One evaluation pass: schedules, then the fleet boost sequencer, then nudges."""
    rules = load_rules()
    schedules = load_schedules()
    # Nothing active → don't even hit MELCloud. Keeps a 24/7 idle engine silent
    # on the network until the user enables a rule or at least one schedule
    # entry; disabled entries may still persist for later UI reactivation.
    if not any(rule.enabled for rule in rules.values()) and not any(
        entry.enabled for entries in schedules.values() for entry in entries
    ):
        state.overrides.forget_all()
        return

    devices = await fetch_units()
    now = datetime.now(HOME_TZ)
    monotonic = time.monotonic()

    # One shared FusionSolar read per tick (already 60s-cached upstream), only
    # when at least one unit has opted in.
    energy = None
    if any(rule.boost_enabled or rule.early_start_enabled for rule in rules.values()):
        energy = await fetch_energy_state()
    surplus = energy.pv_surplus_w if energy is not None else None
    as_of = energy.as_of if energy is not None else None
    state.surplus.add(monotonic, surplus)

    # --- Pass 1: schedules, then who is eligible to be steered at all. ---
    steerable: List[Steerable] = []
    early: Dict[str, EarlyStart] = {}
    for unit in devices:
        uid = unit.unit_id

        entries = schedules.get(uid, [])
        if await _fire_due_schedules(config, state, unit, entries, now, monotonic):
            state.idle.reset(uid)
            continue  # a schedule just changed power/profile; skip a same-tick nudge

        rule = rules.get(uid)
        overridden = overridden_now(
            state, unit, rule, entries, now,
            judge=not _verify_running(state, uid) and not _idle_recovery_running(state, uid),
        )
        _watch_idle(config, state, unit, monotonic)

        start = None if overridden else early_start_for(
            state, unit, rule, entries, now, monotonic,
            surplus_on_w=config.boost_surplus_on_w,
        )
        if start is not None:
            early[uid] = start
        target = target_for_mode(rule, unit.operation_mode) if rule is not None else None
        left_alone = _not_steerable(state, unit, rule, target, overridden)
        stop_boost = left_alone or (None if rule.boost_enabled else "boost_disabled")
        if stop_boost is not None and state.boost_active.get(uid):
            set_boost(
                state, uid, unit.name, False, monotonic,
                surplus_w=surplus, reason=stop_boost, as_of=as_of,
            )
        if left_alone is None:
            steerable.append(Steerable(unit=unit, rule=rule, target=target))

    # --- Pass 2: one fleet-wide boost decision. Evaluated every tick,
    # deliberately not gated by the adjust throttle below, so hysteresis,
    # min-duration and settle timing all track real elapsed time. ---
    await _coordinate_boost(config, state, steerable, surplus, as_of, monotonic, early)

    # --- Pass 3: the steady-state steering nudge, unchanged. An
    # already-boosted unit is back on the gradual one-step-per-interval law here;
    # only the admission/shed transition itself jumps (see _coordinate_boost). ---
    for item in steerable:
        await _nudge_setpoint(config, state, item, monotonic)


async def _nudge_setpoint(
    config: AutomationConfig, state: "_EngineState", item: Steerable, monotonic: float
) -> None:
    """Move one steerable unit's setpoint a step toward its (boosted) target."""
    unit, rule = item.unit, item.rule
    uid = unit.unit_id
    last = state.last_adjust.get(uid, 0.0)
    if monotonic - last < config.adjust_interval_s:
        return

    is_boosting = state.boost_active.get(uid, False)
    effective_target = boosted_target(
        operation_mode=unit.operation_mode,
        target=item.target,
        boost_offset_c=rule.boost_offset_c,
        is_boosting=is_boosting,
    )

    tmin, tmax = _mode_range(unit)
    new = next_setpoint(
        operation_mode=unit.operation_mode,
        room_temperature=unit.room_temperature,
        set_temperature=unit.set_temperature,
        target=effective_target,
        buffer=config.buffer_c,
        step=float(unit.temp_step) or 0.5,
        tmin=tmin,
        tmax=tmax,
    )
    # Record the cadence even on a hold so a steady room is re-checked at the
    # adjust interval, not every poll.
    state.last_adjust[uid] = monotonic
    if new is None:
        return
    try:
        logger.info(
            "🌡️ '%s' room %.1f vs target %.1f%s → setpoint %.1f→%.1f",
            unit.name, unit.room_temperature, effective_target,
            " (boosted)" if is_boosting else "", unit.set_temperature, new,
        )
        await _engine_write(state, uid, steering=True, set_temperature=new)
    except Exception as exc:  # noqa: BLE001 — never kill the loop
        logger.warning("⚠️ Setpoint nudge failed for %s: %s", uid, exc)


@dataclass
class _EngineState:
    """Timing/edge state keyed by unit id; the schedule latch and open checks are persisted."""

    config: AutomationConfig = field(default_factory=AutomationConfig)
    # Held for a whole tick, and for a whole preset load (engine_paused).
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_adjust: Dict[str, float] = field(default_factory=dict)  # monotonic ts of last setpoint write
    boost_active: Dict[str, bool] = field(default_factory=dict)  # is this unit currently solar-boosted
    boost_since: Dict[str, float] = field(default_factory=dict)  # monotonic ts the current boost started
    boost_shed_at: Dict[str, float] = field(default_factory=dict)  # monotonic ts each unit last left boost
    # "unit:entry" -> local date the schedule entry last fired.
    latch: DailyFireLatch = field(default_factory=lambda: DailyFireLatch(FIRE_LATCH_POLICY))
    # Solar turn on: the averaged surplus, and unit id -> local date of its last early start.
    surplus: SurplusAverage = field(default_factory=SurplusAverage)
    early_latch: DailyFireLatch = field(
        default_factory=lambda: DailyFireLatch(EARLY_START_LATCH_POLICY)
    )
    # Coordinator state. boost_order is the *admission order* — an explicit
    # ordered record, because boost_since is a dict of transition stamps and is
    # the wrong shape to reason about LIFO shedding with.
    boost_order: List[str] = field(default_factory=list)
    last_boost_change: Optional[float] = None  # monotonic ts of the last admit/shed
    last_boost_as_of: Optional[str] = None  # solar bucket that change was made against
    boost_hold_logged: Optional[Tuple[str, str]] = None  # (reason, unit) hold episode already logged
    boost_settle_logged: Optional[int] = None  # settle interval already announced
    # unit id -> the background check watching that unit's latest schedule fire
    verify_tasks: Dict[str, asyncio.Task] = field(default_factory=dict)
    # Schedule fires whose check has not concluded, resumed after a restart.
    pending: PendingVerifications = field(default_factory=PendingVerifications)
    # Units reading on while not running, and the one recovery running per unit.
    idle: IdleTracker = field(default_factory=IdleTracker)
    idle_tasks: Dict[str, asyncio.Task] = field(default_factory=dict)
    # Units a person changed by hand, and what each unit is expected to read.
    overrides: OverrideTracker = field(default_factory=OverrideTracker)


# The running engine's state, for the API layer to read live "is this unit
# currently boosted" without a second event loop/store. None when the
# engine is disabled or hasn't started yet — read via get_boost_active().
_ENGINE_STATE: Optional[_EngineState] = None


def get_boost_active(unit_id: str) -> bool:
    """True if the running engine currently has this unit solar-boosted."""
    return bool(_ENGINE_STATE and _ENGINE_STATE.boost_active.get(unit_id, False))


def get_idle_flagged(unit_id: str) -> bool:
    """True if the running engine has flagged this unit as on but not running."""
    return bool(_ENGINE_STATE and _ENGINE_STATE.idle.is_flagged(unit_id))


# --------------------------------------------------------- manual overrides
def get_override(unit_id: str, entries: Collection[ScheduleEntry]) -> Optional[Dict[str, Any]]:
    """The unit's manual override for the API, ``None`` when none is in force."""
    return override_payload(_ENGINE_STATE, unit_id, entries) if _ENGINE_STATE else None


def manual_change(unit_id: str, **change: Any) -> AsyncContextManager[None]:
    """Wrap a person's write to a unit, and hold the engine off the result."""
    return hold_manual_change(_ENGINE_STATE, unit_id, **change)


def resume_unit(unit_id: str) -> bool:
    """End a unit's override so the next tick steers it; False when it had none."""
    state = _ENGINE_STATE
    if state is None or not end_override(state, unit_id, "resume"):
        return False
    state.last_adjust[unit_id] = float("-inf")
    return True


# ------------------------------------------------------------- preset loads
# What app.webapp.hvac_preset_load needs of the engine: to hold it between two
# ticks, and to put a unit where the new plan has it, checked like any fire.
def engine_running() -> bool:
    """True when this process runs the engine, so its schedules fire here."""
    return _ENGINE_STATE is not None


@asynccontextmanager
async def engine_paused() -> AsyncIterator[Optional[_EngineState]]:
    """Hold the engine between two ticks; yields its state, ``None`` when it is off."""
    state = _ENGINE_STATE
    if state is None:
        yield None
        return
    async with state.lock:
        yield state


async def switch_unit(state: _EngineState, unit: DeviceInfo, sched: ScheduleEntry) -> None:
    """Apply one entry outside its own time and verify it like a schedule fire."""
    await _apply_schedule(state, unit, sched)
    state.last_adjust[unit.unit_id] = time.monotonic()
    state.idle.reset(unit.unit_id)
    _start_verification(state.config, state, unit, sched)


async def stop_checks(state: _EngineState) -> Set[str]:
    """Cancel every schedule check and idle recovery; returns their units.

    Either can be between the off and the on of a power cycle, and would then
    put a unit back where the old plan wanted it after a load has moved on.
    """
    running: Dict[asyncio.Task, str] = {
        task: uid
        for tasks in (state.verify_tasks, state.idle_tasks)
        for uid, task in tasks.items()
        if not task.done()
    }
    for task in running:
        task.cancel()
    await asyncio.gather(*running, return_exceptions=True)
    for uid in running.values():
        state.idle.reset(uid)
    return set(running.values())


def resume_checks(state: _EngineState) -> None:
    """Start the stopped schedule checks again, for a load that did not happen."""
    _resume_verifications(state.config, state)


def recheck(state: _EngineState, unit: DeviceInfo, sched: Optional[ScheduleEntry]) -> None:
    """Replace a stopped check on a unit the load left alone.

    The new plan's own entry is verified instead; without one the old check is
    forgotten, so a restart does not bring it back.
    """
    stopped = state.pending.entries().get(unit.unit_id)
    if stopped is not None:
        state.pending.done(unit.unit_id, stopped["fired_at"])
    if sched is not None:
        _start_verification(state.config, state, unit, sched)


def restart_fire_latch(
    state: _EngineState,
    schedules: Dict[str, List[ScheduleEntry]],
    now: datetime,
    unswitched: Collection[str],
) -> None:
    """Start the once-a-day latch over for a schedule set that was just replaced.

    An entry still inside its fire window was applied by the load, so it is
    spent, except on a unit whose command failed: there the engine retries it.
    """
    spent: Dict[str, str] = {}
    for uid, entries in schedules.items():
        for sched in entries:
            if not sched.enabled or uid in unswitched:
                continue
            day = due_occurrence(sched, now, state.latch.policy, state.config.fire_grace_s)
            if day is not None:
                spent[_latch_key(uid, sched)] = day
    state.latch.replace(spent)


async def _tick_alone(config: AutomationConfig, state: _EngineState) -> None:
    async with state.lock:
        await _tick(config, state)


async def _run(config: AutomationConfig) -> None:
    """Poll → apply schedules → nudge setpoints, until cancelled."""
    global _ENGINE_STATE
    state = _EngineState(config=config)
    _ENGINE_STATE = state
    _resume_verifications(config, state)
    await run_loop(
        lambda: _tick_alone(config, state),
        config.poll_interval_s,
        logger=logger,
        name="HVAC automation",
        # Deliberately no `load_boost_config()` here: this argument is
        # evaluated *before* `run_loop` is entered, so the `tick_fail_msg` below
        # cannot protect it — an unreadable `config/hvac_boost.json` at boot would
        # kill the whole task permanently, with no retry and no restart. The settle
        # interval is logged from the first tick that actually reads it instead.
        start_msg=(
            "🤖 HVAC automation started (poll %ds, adjust %ds, buffer %.1f°C)"
            % (config.poll_interval_s, config.adjust_interval_s, config.buffer_c)
        ),
        tick_fail_msg="⚠️ HVAC automation tick failed: %s",
    )


def start_automation() -> Optional[asyncio.Task]:
    """Start the automation task if enabled; return it (or ``None`` when off)."""
    config = load_automation_config()
    if not config.enabled:
        logger.info("ℹ️ HVAC automation disabled (HVAC_AUTOMATION_ENABLED) — not steering units")
        return None
    return asyncio.create_task(_run(config), name="hvac-automation")

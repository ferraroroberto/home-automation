"""Background Tesla sampler — owned by the webapp lifecycle, read-only.

One asyncio task started in the FastAPI lifespan, only where the automation
engines are on and this process holds the ownership lock, so the car is never
polled from a dev, worktree or test boot. It reads the owner's settings
(``src.devices.car.tesla_settings``) on every tick, so switching collection on or
off or changing an interval applies on the next tick, with no restart. While
collection is off (the default: every read is a billed Fleet API request) a
tick does nothing.

The cadence is built around not keeping the car awake. Every read first asks
for the car's connectivity state, which does not wake it; ``vehicle_data`` is
fetched only while it is online. Then:

* driving or charging — read every ``active_interval_s`` (240 s),
  straight to ``vehicle_data`` with no separate state check;
* just parked after a drive — the same, for ``TESLA_SETTLE_S`` (900 s), so a
  short stop is read as parked and splits the drive in two, and the drive's
  end place is read close to the arrival. The budget guard paces these reads
  like any active one;
* online but idle — every ``idle_interval_s`` (1800 s), long enough for
  the car to fall asleep between reads (data reads reset its sleep timer;
  state checks do not). Where that interval is set shorter, the quiet window
  does the same job: after ``TESLA_IDLE_BEFORE_QUIET_S`` (900 s) of idling,
  no data reads for ``TESLA_QUIET_S`` (1200 s);
* asleep or offline — a state check every ``idle_interval_s``.

Every Fleet API request is billed (Data: 500 requests per $1, with a $10
monthly account discount), so the defaults are sized to stay inside the
discount (worked through in ``docs/energy/tesla.md``), and every read logs its state
and today's request count at info level. Before each read
``src.devices.car.tesla_budget`` checks the month against the owner's budget: it
stretches the intervals when the projection reaches it and stops reading when
it is used up. Settings or a request count that cannot be read mean no read.
While collection is on, the account's billed Supercharger history is also read
every few hours (``src.devices.car.supercharger_history``); that asks Tesla's
servers, not the car, and stops with the budget guard like any read.
The blocking file and SQLite work runs on the ``src.pools`` background pool.

Every read with a position also keeps it as one of the car's trail points
(``src.devices.car.trail``), with its speed and gear, so a drive has a coarse
route even with no phone aboard. That costs no request: the position comes in
the ``vehicle_data`` answer the read asked for anyway.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Optional

from dotenv import load_dotenv

from app.webapp._task_loop import run_loop
from src._env import _env_int
from src.devices.car import (
    supercharger_history,
    tesla_budget,
    tesla_client,
    tesla_history,
    trip_places,
)
from src.devices.car.tesla_settings import load_tesla_settings
from src.pools import BACKGROUND, run_in

logger = logging.getLogger(__name__)

# The loop wakes this often to decide whether a read is due; the read
# cadence itself comes from :class:`TeslaSamplerConfig`.
_LOOP_TICK_S = 30


@dataclass(frozen=True)
class TeslaSamplerConfig:
    enabled: bool = False
    active_interval_s: int = 240
    idle_interval_s: int = 1800
    idle_before_quiet_s: int = 900
    quiet_s: int = 1200
    settle_s: int = 900


def load_sampler_config() -> TeslaSamplerConfig:
    """The owner's settings plus the quiet window, which only ``.env`` sets."""
    load_dotenv(override=True)
    settings = load_tesla_settings()
    return TeslaSamplerConfig(
        enabled=settings.enabled,
        active_interval_s=settings.active_interval_s,
        idle_interval_s=settings.idle_interval_s,
        idle_before_quiet_s=max(60, _env_int("TESLA_IDLE_BEFORE_QUIET_S", 900)),
        quiet_s=max(60, _env_int("TESLA_QUIET_S", 1200)),
        settle_s=max(0, _env_int("TESLA_SETTLE_S", 900)),
    )


@dataclass
class CadenceState:
    """In-memory timing (monotonic seconds); not persisted."""

    last_read: Optional[float] = None
    active: bool = False
    # When the current online-but-idle stretch began; None while active/asleep.
    idle_since: Optional[float] = None
    quiet_until: float = 0.0
    # Reads stay at the active interval until then, after the last driving read.
    settle_until: float = 0.0
    guard: tesla_budget.GuardState = tesla_budget.GuardState.CLEAR


def read_due(state: CadenceState, config: TeslaSamplerConfig, now: float) -> bool:
    """Whether a read is due now (pure, so the cadence is unit-testable)."""
    if state.last_read is None:
        return True
    interval = config.active_interval_s if state.active else config.idle_interval_s
    return now - state.last_read >= interval


def data_allowed(state: CadenceState, now: float) -> bool:
    """False inside the quiet window that lets an idle car fall asleep."""
    return now >= state.quiet_until


def note_reading(state: CadenceState, config: TeslaSamplerConfig, reading: tesla_client.TeslaReading,
                 now: float) -> None:
    """Advance the cadence from a reading (pure apart from ``state``)."""
    state.last_read = now
    sample = reading.sample
    if sample is not None and sample.driving:
        state.settle_until = now + config.settle_s
    if sample is not None and (sample.driving or sample.charging):
        state.active, state.idle_since, state.quiet_until = True, None, 0.0
        return
    if not reading.awake:
        state.active, state.idle_since, state.settle_until = False, None, 0.0
        return
    if sample is not None and now < state.settle_until:
        state.active, state.idle_since = True, None
        return
    state.active = False
    if sample is None:
        return  # a state-only check inside the quiet window: the idle clock is paused
    if state.idle_since is None:
        state.idle_since = now
    elif now - state.idle_since >= config.idle_before_quiet_s:
        state.quiet_until = now + config.quiet_s
        state.idle_since = None
        logger.info("🚗 Tesla idle %d s — pausing data reads %d s so it can sleep",
                    config.idle_before_quiet_s, config.quiet_s)


def _budget_status() -> tesla_budget.BudgetStatus:
    return tesla_budget.evaluate(load_tesla_settings(), tesla_budget.load_usage())


def _note_guard(state: CadenceState, status: tesla_budget.BudgetStatus) -> None:
    """Log the guard when it changes, so the log says why the cadence did."""
    if status.guard == state.guard:
        return
    state.guard = status.guard
    logger.info(
        "🚗 Tesla budget guard: %s (projected %d of %d requests; active %ds, idle %ds)",
        status.guard.value, status.projected_requests, status.budget_requests,
        status.active_interval_s, status.idle_interval_s,
    )


async def _within_budget(state: CadenceState, config: TeslaSamplerConfig, now: float) -> bool:
    """Whether a read due by the configured cadence is still due under the budget."""
    status = await run_in(BACKGROUND, _budget_status)
    _note_guard(state, status)
    if status.guard is tesla_budget.GuardState.PAUSED:
        return False
    paced = replace(config, active_interval_s=status.active_interval_s, idle_interval_s=status.idle_interval_s)
    return read_due(state, paced, now)


async def _import_bills() -> None:
    """Read the Supercharger bills when due and the budget still allows a request."""
    try:
        if not await run_in(BACKGROUND, supercharger_history.import_due):
            return
        if (await run_in(BACKGROUND, _budget_status)).guard is tesla_budget.GuardState.PAUSED:
            return
        await supercharger_history.import_history()
    except Exception as exc:  # noqa: BLE001 — the bills never stop the car being read
        logger.warning("⚠️ Supercharger history import failed: %s", exc)


async def _tick(state: CadenceState) -> None:
    config = await run_in(BACKGROUND, load_sampler_config)
    if not config.enabled:
        # Forget what the car was doing: after a gap, ask for its state before its data.
        state.active, state.idle_since = False, None
        return
    await _import_bills()
    history = await run_in(BACKGROUND, tesla_history.load_history_config)
    now = time.monotonic()
    if read_due(state, config, now) and await _within_budget(state, config, now):
        reading = await tesla_client.read_vehicle(
            with_data=data_allowed(state, now), known_awake=state.active
        )
        note_reading(state, config, reading, now)
        try:
            await run_in(BACKGROUND, tesla_history.record_status, reading.state, reading.error)
            place = None
            if reading.position is not None:
                await run_in(BACKGROUND, tesla_history.record_position, reading.position)
                if reading.sample is not None and not reading.sample.driving:
                    place = await run_in(BACKGROUND, trip_places.place_label, reading.position)
            if reading.sample is not None:
                await run_in(BACKGROUND, tesla_history.record_sample, reading.sample, place=place)
                if reading.position is not None:
                    await run_in(BACKGROUND, tesla_history.record_car_point, reading.position, reading.sample)
                await run_in(BACKGROUND, tesla_history.refresh_sessions, history)
        except Exception as exc:  # noqa: BLE001 — a store failure never kills the loop
            logger.warning("⚠️ Tesla history write failed: %s", exc)
        usage = await run_in(BACKGROUND, tesla_budget.load_usage)
        logger.info("🚗 Tesla %s (requests today: %d, this month: %d)", reading.state, usage.today, usage.month)


async def _run() -> None:
    try:
        await run_in(BACKGROUND, tesla_history.init_db)
    except Exception as exc:  # noqa: BLE001 — the settings are still read; each write logs its own failure
        logger.warning("⚠️ Could not init Tesla history DB: %s", exc)
    state = CadenceState()
    await run_loop(
        lambda: _tick(state),
        _LOOP_TICK_S,
        logger=logger,
        name="Tesla sampler",
        start_msg="🚗 Tesla sampler started (reads its settings every %ds)" % _LOOP_TICK_S,
        tick_fail_msg="⚠️ Tesla sampler tick failed: %s",
    )


def start_tesla_sampler() -> asyncio.Task:
    """Start the sampler task. It reads the car only while collection is on."""
    return asyncio.create_task(_run(), name="tesla-sampler")

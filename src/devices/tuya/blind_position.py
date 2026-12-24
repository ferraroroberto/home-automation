"""Estimated blind positions, the timed presets and the guided calibration.

A position is a fraction down: 0 fully up, 1 fully down, ``None`` unknown. It
is worked out from the commands this process delivered and the calibrated
travel time (:mod:`src.devices.tuya.blind_timing`), so it is unknown until a
move has run a full travel time, and a move made outside the app (wall switch,
vendor app) goes unseen until the next full move.

A preset sends the move, then a Stop on a monotonic timer, through the same
newest-command-wins path as every other blind command
(:mod:`src.devices.tuya.blind_automation`): any newer command to that blind
cancels the pending Stop.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Optional, Set

from src._schedule_store import StoreUnreadableError
from src.devices.tuya import blind_automation as blinds
from src.devices.tuya.blind_timing import (
    BlindTiming,
    load_blind_timing,
    record_calibration,
)

logger = logging.getLogger(__name__)

PRESETS: tuple[float, ...] = (0.25, 0.5, 0.75)
# Closer to the target than this is already there: a shorter run than the
# relay and motor can act on.
_AT_TARGET = 0.02
# The blind goes up this much longer than its travel time before a preset from
# an unknown position, so a slightly short calibration still reaches the top,
# where its own limit switch stops it.
_FULL_UP_MARGIN = 1.1


class NotCalibratedError(ValueError):
    """The blind has no travel time for both directions yet."""


class CalibrationError(ValueError):
    """The calibration step does not fit the one in progress."""


class BlindSendError(RuntimeError):
    """The blind did not accept the command."""


def _direction(action: str) -> str:
    return "down" if action == "close" else "up"


@dataclass
class _Track:
    position: Optional[float] = None
    # "open" / "close" while the blind is estimated to be travelling.
    moving: Optional[str] = None
    started: float = 0.0


@dataclass(frozen=True)
class Estimate:
    position: Optional[float]
    moving: Optional[str]
    # Seconds until a moving blind reaches its end; 0 when it is still.
    remaining_s: float = 0.0


class PositionTracker:
    """Where each blind probably is, from the commands delivered to it."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._tracks: Dict[str, _Track] = {}
        # Commands are delivered from worker threads.
        self._guard = threading.Lock()

    def reset(self) -> None:
        with self._guard:
            self._tracks.clear()

    def _read(self, device_id: str, timing: BlindTiming) -> Estimate:
        track = self._tracks.setdefault(device_id, _Track())
        if track.moving is None:
            return Estimate(track.position, None)
        travel = timing.travel_s(_direction(track.moving))
        if travel is None:
            return Estimate(None, track.moving)
        elapsed = self.clock() - track.started
        end = 1.0 if track.moving == "close" else 0.0
        if elapsed >= travel:
            track.position, track.moving = end, None
            return Estimate(end, None)
        position = track.position
        if position is not None:
            step = elapsed / travel * (1 if end else -1)
            position = min(1.0, max(0.0, position + step))
        return Estimate(position, track.moving, travel - elapsed)

    def estimate(self, device_id: str, timing: Optional[BlindTiming] = None) -> Estimate:
        timing = timing or load_blind_timing(device_id)
        with self._guard:
            return self._read(device_id, timing)

    def delivered(self, device_id: str, action: str, ok: bool) -> None:
        """The newest command to a blind was delivered, or failed to be."""
        try:
            timing = load_blind_timing(device_id)
        except StoreUnreadableError as exc:
            # Runs inside the send path: the estimate is lost, never the command.
            logger.warning("⚠️ Blind %s: timing unreadable, position unknown: %s", device_id, exc)
            timing, ok = BlindTiming(), False
        with self._guard:
            position = self._read(device_id, timing).position
            track = self._tracks[device_id]
            track.moving = None
            # A failed send may still have reached the blind.
            track.position = position if ok else None
            if ok and action != "stop":
                track.moving, track.started = action, self.clock()

    def set_position(self, device_id: str, position: float) -> None:
        with self._guard:
            self._tracks[device_id] = _Track(position=position)


@dataclass(frozen=True)
class PresetStart:
    # "moving", or "there" when the blind already is at the preset.
    status: str
    goes_up_first: bool = False


@dataclass(frozen=True)
class _Calibration:
    direction: str
    started: float
    command: int


def _resolve(
    first: "asyncio.Future[blinds.BlindOutcome]", send: "asyncio.Task[blinds.BlindOutcome]"
) -> None:
    if first.done() or send.cancelled():
        return
    error = send.exception()
    if error is None:
        first.set_result(send.result())
    else:
        first.set_exception(error)


class BlindPresets:
    """Runs the timed preset moves and the calibration of every blind."""

    def __init__(
        self,
        tracker: Optional[PositionTracker] = None,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.tracker = tracker or PositionTracker()
        self.sleep = sleep
        self._runs: Dict[str, "asyncio.Task[None]"] = {}
        self._stop_at: Dict[str, float] = {}
        self._calibrations: Dict[str, _Calibration] = {}
        self._sends: Set["asyncio.Task[blinds.BlindOutcome]"] = set()

    @property
    def clock(self) -> Callable[[], float]:
        return self.tracker.clock

    def reset(self) -> None:
        for task in self._runs.values():
            if not task.done() and not task.get_loop().is_closed():
                task.cancel()
        self._runs.clear()
        self._stop_at.clear()
        self._calibrations.clear()
        self.tracker.reset()

    def calibrating(self, device_id: str) -> Optional[str]:
        calibration = self._calibrations.get(device_id)
        if calibration and blinds.is_newest_command(device_id, calibration.command):
            return calibration.direction
        return None

    def status(self, device_id: str) -> Estimate:
        """The estimate, with ``remaining_s`` counted to a pending timed Stop."""
        estimate = self.tracker.estimate(device_id)
        stop_at = self._stop_at.get(device_id)
        run = self._runs.get(device_id)
        if estimate.moving and stop_at and run and not run.done():
            return Estimate(
                estimate.position, estimate.moving, max(0.0, stop_at - self.clock())
            )
        return estimate

    async def _stop(self, device_id: str) -> None:
        """Send Stop now, with the Stop retries; a newer command ends them."""
        command = blinds.note_blind_command([device_id])
        outcome = await blinds.send_blind(device_id, "stop", command)
        if outcome.ok or outcome.superseded:
            return
        report = await blinds.retry_failed_blinds("stop", [outcome], sleep=self.sleep)
        if report.failed:
            logger.warning("⚠️ Blind %s: timed stop failed, it runs to the end", device_id)

    def _cancel_run(self, device_id: str) -> None:
        run = self._runs.pop(device_id, None)
        if run and not run.done():
            run.cancel()
        self._stop_at.pop(device_id, None)

    # ----------------------------------------------------------- presets
    async def go_to(self, device_id: str, fraction: float) -> PresetStart:
        """Move one blind to ``fraction`` down; returns once the first move is sent.

        An unknown position goes fully up first, then down to the preset.
        """
        if fraction not in PRESETS:
            raise ValueError(f"preset must be one of {', '.join(map(str, PRESETS))}")
        if device_id not in blinds.cover_device_ids():
            raise LookupError(f"not a blind: {device_id}")
        timing = load_blind_timing(device_id)
        if not timing.complete:
            raise NotCalibratedError("calibrate this blind first")
        estimate = self.tracker.estimate(device_id, timing)
        self._cancel_run(device_id)
        self._calibrations.pop(device_id, None)
        position = estimate.position
        if position is not None and abs(fraction - position) < _AT_TARGET:
            if estimate.moving:
                await self._stop(device_id)
            return PresetStart("there")

        first: "asyncio.Future[blinds.BlindOutcome]" = asyncio.get_running_loop().create_future()
        run = asyncio.create_task(self._run(device_id, fraction, position, timing, first))
        self._runs[device_id] = run
        outcome = await first
        if not outcome.ok and not outcome.superseded:
            raise BlindSendError(outcome.error or "the blind did not answer")
        return PresetStart("moving", goes_up_first=position is None)

    async def _run(
        self,
        device_id: str,
        fraction: float,
        position: Optional[float],
        timing: BlindTiming,
        first: "asyncio.Future[blinds.BlindOutcome]",
    ) -> None:
        try:
            if position is None:
                up_s = timing.travel_s("up") or 0.0
                if not await self._leg(device_id, "open", up_s * _FULL_UP_MARGIN, first):
                    return
                position = 0.0
            action = "close" if fraction > position else "open"
            travel = timing.travel_s(_direction(action)) or 0.0
            run_s = abs(fraction - position) * travel
            if await self._leg(device_id, action, run_s, first):
                logger.info(
                    "ℹ️ Blind %s: %.0f%% down after %.1f s, stopping", device_id,
                    fraction * 100, run_s,
                )
                await self._stop(device_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a background run must not die silently
            logger.error("❌ Blind %s preset failed: %s", device_id, exc)
            if not first.done():
                first.set_exception(exc)

    async def _leg(
        self,
        device_id: str,
        action: str,
        run_s: float,
        first: "asyncio.Future[blinds.BlindOutcome]",
    ) -> bool:
        """Send ``action`` and wait ``run_s``; whether it is still the newest command."""
        command = blinds.note_blind_command([device_id])
        send = asyncio.create_task(blinds.send_blind(device_id, action, command))
        self._sends.add(send)
        send.add_done_callback(self._sends.discard)
        # go_to() answers with the first send's outcome, however late it lands.
        send.add_done_callback(lambda done: _resolve(first, done))
        self._stop_at[device_id] = self.clock() + run_s
        timer = asyncio.ensure_future(self.sleep(run_s))
        try:
            await asyncio.wait({send, timer}, return_when=asyncio.FIRST_COMPLETED)
            if send.done():
                outcome = send.result()
                if outcome.superseded:
                    return False
                if not outcome.ok:
                    logger.warning(
                        "⚠️ Blind %s: %s not accepted (%s), stopping", device_id, action,
                        outcome.error,
                    )
                    if not first.done():
                        first.set_result(outcome)
                    await self._stop(device_id)
                    return False
                # The run is timed from delivery, not from the tap.
                timer.cancel()
                self._stop_at[device_id] = self.clock() + run_s
                await self.sleep(run_s)
            else:
                # A send still hanging must not hold the Stop back.
                await timer
        finally:
            timer.cancel()
        return blinds.is_newest_command(device_id, command)

    # ------------------------------------------------------- calibration
    async def start_calibration(self, device_id: str, direction: str) -> None:
        """Send the move whose travel time is being measured."""
        if device_id not in blinds.cover_device_ids():
            raise LookupError(f"not a blind: {device_id}")
        self._cancel_run(device_id)
        action = "close" if direction == "down" else "open"
        command = blinds.note_blind_command([device_id])
        outcome = await blinds.send_blind(device_id, action, command)
        if not outcome.ok:
            raise BlindSendError(outcome.error or "a newer command reached the blind")
        self._calibrations[device_id] = _Calibration(direction, self.clock(), command)

    def finish_calibration(self, device_id: str, direction: str) -> BlindTiming:
        """The blind reached the end: store how long it took."""
        calibration = self._calibrations.get(device_id)
        if calibration is None or calibration.direction != direction:
            raise CalibrationError("no calibration running, press Start first")
        if not blinds.is_newest_command(device_id, calibration.command):
            self._calibrations.pop(device_id)
            raise CalibrationError("another command reached the blind, start again")
        timing = record_calibration(device_id, direction, self.clock() - calibration.started)
        self._calibrations.pop(device_id)
        self.tracker.set_position(device_id, 1.0 if direction == "down" else 0.0)
        return timing

    async def cancel_calibration(self, device_id: str) -> None:
        """Abandon a calibration, stopping the blind if it is still the mover."""
        running = self.calibrating(device_id)
        self._calibrations.pop(device_id, None)
        if running:
            await self._stop(device_id)


presets = BlindPresets()
blinds.delivery_listeners.append(presets.tracker.delivered)

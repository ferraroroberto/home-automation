"""Estimated blind positions, the timed presets and the guided calibration.

A position is a fraction down: 0 fully up, 1 fully down, ``None`` unknown. It
is worked out from the commands this process delivered and the calibrated
travel time (:mod:`src.devices.tuya.blind_timing`), so it is unknown until a
move has run a full travel time, and a move made outside the app (wall switch,
vendor app) goes unseen until the next full move.

It is kept in the gitignored ``config/blind_positions.json``, so a restart does
not forget it. A move under way is stored with its start time: with the timed
Stop gone along with the process, the blind runs to its end.

Every time counts from when the blind got a command, not from when the send
returned: the client waits a fixed second for the answer after the frame is out.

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
from dataclasses import asdict, dataclass, replace
from typing import Any, Awaitable, Callable, Dict, Literal, Optional, Set

from src._atomic_json import write_json_atomic
from src._schedule_store import StoreUnreadableError, read_json
from src.devices.tuya import blind_automation as blinds
from src.devices.tuya.blind_timing import (
    BlindTiming,
    load_blind_timing,
    record_calibration,
)
from src.devices.tuya.tuya_client import COVER_SEND_WAIT_S
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

POSITIONS_PATH = CONFIG_DIR / "blind_positions.json"

# Why a still blind has no position: nothing has run a full travel yet, a move
# that began from an unknown position was cut short, or a command may or may not
# have reached the blind.
UnknownReason = Literal["no_full_move", "from_unknown", "unconfirmed"]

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
    # When the move started, on the tracker's monotonic clock.
    started: float = 0.0
    # Wall time (epoch seconds) the position of a still blind was recorded.
    at: Optional[float] = None
    reason: Optional[UnknownReason] = None


@dataclass(frozen=True)
class Estimate:
    position: Optional[float]
    moving: Optional[str]
    # Seconds until a moving blind reaches its end; 0 when it is still.
    remaining_s: float = 0.0
    recorded_at: Optional[float] = None
    unknown_reason: Optional[UnknownReason] = None


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class PositionTracker:
    """Where each blind probably is, from the commands delivered to it."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.clock = clock
        self.wall = wall
        # None until the stored positions are read, on first use.
        self._loaded: Optional[Dict[str, _Track]] = None
        # Commands are delivered from worker threads.
        self._guard = threading.Lock()

    def reset(self) -> None:
        """Forget what is in memory; the next use reads the stored positions."""
        with self._guard:
            self._loaded = None

    # The methods below run with the guard held.

    def _tracks(self) -> Dict[str, _Track]:
        if self._loaded is None:
            self._loaded = self._load()
        return self._loaded

    def _load(self) -> Dict[str, _Track]:
        try:
            raw = read_json(POSITIONS_PATH, {"blinds": {}})
            entries = dict(raw["blinds"])
        except (StoreUnreadableError, KeyError, TypeError, ValueError) as exc:
            logger.warning("⚠️ Blind positions unreadable, all unknown: %s", exc)
            return {}
        now, wall = self.clock(), self.wall()
        tracks: Dict[str, _Track] = {}
        for device_id, entry in entries.items():
            if not isinstance(entry, dict):
                logger.warning("⚠️ Blind %s: stored position unreadable, unknown", device_id)
                continue
            position = _number(entry.get("position"))
            if position is not None and not 0.0 <= position <= 1.0:
                position = None
            track = _Track(position=position, at=_number(entry.get("at")))
            if entry.get("reason") in ("from_unknown", "unconfirmed"):
                track.reason = entry["reason"]
            began = _number(entry.get("started"))
            if entry.get("moving") in ("open", "close") and began is not None:
                track.moving = entry["moving"]
                track.started = now - max(0.0, wall - began)
            tracks[str(device_id)] = track
        logger.info("ℹ️ Read the positions of %d blind(s)", len(tracks))
        return tracks

    def _wall_at(self, moment: float) -> float:
        """The wall time of a moment on the monotonic clock."""
        return self.wall() - (self.clock() - moment)

    def _save(self) -> None:
        entries: Dict[str, Dict[str, Any]] = {}
        for device_id, track in self._tracks().items():
            entry = asdict(track)
            entry["started"] = self._wall_at(track.started) if track.moving else None
            entries[device_id] = entry
        try:
            write_json_atomic(POSITIONS_PATH, {"blinds": entries})
        except OSError as exc:
            # Runs inside the send path: the record is lost, never the command.
            logger.warning("⚠️ Blind positions not saved: %s", exc)

    def _read(self, device_id: str, timing: BlindTiming, now: float) -> Estimate:
        track = self._tracks().setdefault(device_id, _Track())
        travel = timing.travel_s(_direction(track.moving)) if track.moving else None
        if track.moving and travel is not None and now - track.started >= travel:
            track.position = 1.0 if track.moving == "close" else 0.0
            track.moving, track.reason = None, None
            track.at = self._wall_at(track.started + travel)
            logger.info(
                "ℹ️ Blind %s: full travel done, %.0f%% down", device_id, track.position * 100
            )
            self._save()
        if track.moving is None:
            if track.position is not None:
                return Estimate(track.position, None, recorded_at=track.at)
            return Estimate(None, None, unknown_reason=track.reason or "no_full_move")
        if travel is None:
            return Estimate(None, track.moving)
        elapsed = max(0.0, now - track.started)
        position = track.position
        if position is not None:
            step = elapsed / travel * (1 if track.moving == "close" else -1)
            position = min(1.0, max(0.0, position + step))
        return Estimate(position, track.moving, travel - elapsed)

    # End of the guarded methods.

    def estimate(self, device_id: str, timing: Optional[BlindTiming] = None) -> Estimate:
        timing = timing or load_blind_timing(device_id)
        with self._guard:
            return self._read(device_id, timing, self.clock())

    def delivered(
        self, device_id: str, action: str, ok: bool, sent_at: Optional[float] = None
    ) -> None:
        """The newest command to a blind reached it at ``sent_at``, or failed to."""
        at = self.clock() if sent_at is None else sent_at
        try:
            timing = load_blind_timing(device_id)
        except StoreUnreadableError as exc:
            # Runs inside the send path: the estimate is lost, never the command.
            logger.warning("⚠️ Blind %s: timing unreadable, position unknown: %s", device_id, exc)
            timing, ok = BlindTiming(), False
        with self._guard:
            position = self._read(device_id, timing, at).position
            track = self._tracks()[device_id]
            if not ok:
                # A failed send may still have reached the blind.
                self._tracks()[device_id] = _Track(reason="unconfirmed")
            elif action != "stop":
                self._tracks()[device_id] = _Track(
                    position=position,
                    moving=action,
                    started=at,
                    reason=None if position is not None else "from_unknown",
                )
            elif track.moving:
                self._tracks()[device_id] = _Track(
                    position=position,
                    at=None if position is None else self._wall_at(at),
                    reason=None if position is not None else "from_unknown",
                )
                logger.info(
                    "ℹ️ Blind %s: stopped, %s", device_id,
                    "position unknown" if position is None else f"{position * 100:.0f}% down",
                )
            else:
                # A Stop to a still blind changes nothing.
                return
            self._save()

    def set_position(self, device_id: str, position: Optional[float]) -> None:
        with self._guard:
            self._tracks()[device_id] = (
                _Track(reason="unconfirmed")
                if position is None
                else _Track(position=position, at=self.wall())
            )
            self._save()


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
            return replace(estimate, remaining_s=max(0.0, stop_at - self.clock()))
        return estimate

    async def _stop(self, device_id: str) -> Optional[float]:
        """Send Stop now, with the Stop retries; a newer command ends them.

        Returns when the blind got the first Stop, ``None`` if it did not.
        """
        command = blinds.note_blind_command([device_id])
        outcome = await blinds.send_blind(device_id, "stop", command)
        if outcome.ok or outcome.superseded:
            return outcome.sent_at
        report = await blinds.retry_failed_blinds("stop", [outcome], sleep=self.sleep)
        if report.failed:
            logger.warning("⚠️ Blind %s: timed stop failed, it runs to the end", device_id)
        return None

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
                up_run_s = up_s * _FULL_UP_MARGIN
                logger.info(
                    "ℹ️ Blind %s: position unknown, fully up first, planned %.1f s", device_id,
                    up_run_s,
                )
                if await self._leg(device_id, "open", up_run_s, first) is None:
                    return
                position = 0.0
            action = "close" if fraction > position else "open"
            travel = timing.travel_s(_direction(action)) or 0.0
            run_s = abs(fraction - position) * travel
            logger.info(
                "ℹ️ Blind %s: %.0f%% to %.0f%% down, planned %s for %.1f s of %.1f s travel",
                device_id, position * 100, fraction * 100, action, run_s, travel,
            )
            started = await self._leg(device_id, action, run_s, first)
            if started is None:
                return
            stopped = await self._stop(device_id)
            if stopped is not None:
                logger.info(
                    "ℹ️ Blind %s: stop sent, ran %.1f s (planned %.1f s)", device_id,
                    stopped - started, run_s,
                )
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
    ) -> Optional[float]:
        """Send ``action`` and wait until the blind has run ``run_s``.

        Returns when the blind started, or ``None`` when the move was refused
        or a newer command replaced it.
        """
        command = blinds.note_blind_command([device_id])
        send = asyncio.create_task(blinds.send_blind(device_id, action, command))
        self._sends.add(send)
        send.add_done_callback(self._sends.discard)
        # go_to() answers with the first send's outcome, however late it lands.
        send.add_done_callback(lambda done: _resolve(first, done))
        started = self.clock()
        self._stop_at[device_id] = started + run_s
        timer = asyncio.ensure_future(self.sleep(run_s))
        try:
            await asyncio.wait({send, timer}, return_when=asyncio.FIRST_COMPLETED)
            if send.done():
                outcome = send.result()
                if outcome.superseded:
                    return None
                if not outcome.ok:
                    logger.warning(
                        "⚠️ Blind %s: %s not accepted (%s), stopping", device_id, action,
                        outcome.error,
                    )
                    if not first.done():
                        first.set_result(outcome)
                    await self._stop(device_id)
                    return None
                timer.cancel()
                started = started if outcome.sent_at is None else outcome.sent_at
                self._stop_at[device_id] = started + run_s
                wait_s = max(0.0, started + run_s - self.clock())
                logger.info(
                    "ℹ️ Blind %s: %s started %.1f s ago, stop scheduled in %.1f s", device_id,
                    action, self.clock() - started, wait_s,
                )
                await self.sleep(wait_s)
            else:
                # A send still out must not hold the Stop back. The Stop will
                # supersede it, so its delivery never reaches the tracker.
                await timer
                if blinds.is_newest_command(device_id, command):
                    self._note_unreturned(device_id, action, started, run_s)
        finally:
            timer.cancel()
        return started if blinds.is_newest_command(device_id, command) else None

    def _note_unreturned(
        self, device_id: str, action: str, started: float, run_s: float
    ) -> None:
        """Track a move whose run ended before its send returned.

        A run shorter than the client's fixed wait always ends first and was
        delivered; a longer one is a blind that is not answering.
        """
        logger.info(
            "ℹ️ Blind %s: %s send not back after %.1f s, stop scheduled now", device_id, action,
            run_s,
        )
        if run_s <= COVER_SEND_WAIT_S:
            self.tracker.delivered(device_id, action, True, started)
        else:
            self.tracker.set_position(device_id, None)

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
        started = self.clock() if outcome.sent_at is None else outcome.sent_at
        self._calibrations[device_id] = _Calibration(direction, started, command)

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

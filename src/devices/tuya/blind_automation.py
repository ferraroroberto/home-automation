"""Blind group control, daily blind schedules and the alarm pairing.

UI-free core for moving several Tuya blinds at once — the house-wide
all-up / all-stop / all-down the Blinds card offers — and for the persisted
up/down schedule that drives the same move, following the
``src.devices.hvac.hvac_automation`` split: decisions, fan-out and persistence live here;
the thin HTTP surfaces are ``app.webapp.routers.home.tuya`` and
``app.webapp.routers.home.blind_schedules``, and the engine that fires due entries
is ``app.webapp.blind_schedules``.

Every blind is a Maxcio-class Tuya curtain switch with exactly one DPS, an
``open/stop/close`` enum and no position feedback, so a group move is just the
per-device :func:`src.devices.tuya.tuya_client.set_cover` sent to each blind. The commands
go out **in parallel** (each blocking TinyTuya call in its own worker thread)
rather than one after another, so the blinds start together instead of
rippling across the house one LAN round trip at a time.

One blind failing never stops the others: the result reports each device's
outcome so the caller can say exactly which blind did not move.

Every move — automatic (schedules, follow-the-alarm) or a manual tap
— then hands the failed blinds to :func:`retry_failed_blinds`, which
retries only those on a backoff: 30/60/120/240 s for up/down, a few seconds
for a Stop, which only helps while the blind is still travelling. Every
command a blind receives is numbered, so a newer command — another schedule,
a manual tap, a Stop — supersedes the pending retry of an older one: an old
"open" can never undo a newer "close" or "stop".

A newer command never waits behind an older send still in flight
(:func:`_send_newest`): a Stop or the opposite direction tapped mid-move goes
out at once, because a blind's command call can block for as long as the
blind is slow to answer. The older call cannot be recalled, so when it
returns after the newer command was already delivered, the newest command is
re-sent: the last command tapped is still the last one the blind receives.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Tuple,
)

from src._schedule_store import (
    ScheduleCore,
    clean_core,
    clean_entry_list,
    load_entry_list,
    save_entry_list,
    spend_one_off,
    switch_off_late_one_offs,
)
from src._toggle_prefs import load_toggle_prefs, save_toggle_prefs
from src.devices.tuya.tuya_client import (
    COVER_SEND_WAIT_S,
    TuyaCommandError,
    TuyaConfigError,
    TuyaDeviceNotFoundError,
    list_devices,
    set_cover,
)
from src.pools import ON_DEMAND, run_in
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

# What BlindOutcome.sent_at is measured on.
clock: Callable[[], float] = time.monotonic

CoverAction = Literal["open", "close", "stop"]
COVER_ACTIONS: tuple[str, ...] = ("open", "close", "stop")


@dataclass(frozen=True)
class BlindOutcome:
    """One blind's result within a group move."""

    device_id: str
    ok: bool
    error: Optional[str] = None
    # The command number this outcome belongs to (see note_blind_command).
    command: int = 0
    # Not sent: a newer command reached this blind first. Neither moved nor failed.
    superseded: bool = False
    # Monotonic time the blind got the command, when it was accepted.
    sent_at: Optional[float] = None


# Delays before each retry of an up/down move's failed blinds:
# four retries, about 7.5 minutes in all.
RETRY_DELAYS_S: tuple[float, ...] = (30.0, 60.0, 120.0, 240.0)
# A Stop retries within the blind's travel time instead: about 15 s.
STOP_RETRY_DELAYS_S: tuple[float, ...] = (2.0, 4.0, 8.0)


def retry_delays(action: str) -> tuple[float, ...]:
    """The backoff a failed ``action`` is retried on."""
    return STOP_RETRY_DELAYS_S if action == "stop" else RETRY_DELAYS_S

# Monotonic command counter and the newest command number per blind. Process
# lifetime is enough: a pending retry only ever lives in this process too.
_command_seq = 0
_latest_command: Dict[str, int] = {}


def note_blind_command(device_ids: Iterable[str]) -> int:
    """Number a new command to ``device_ids`` and make it their newest one.

    Any pending retry of an older command to those blinds is superseded.
    Every path that sends a blind a command goes through :func:`move_blinds`,
    which calls this itself.
    """
    global _command_seq
    _command_seq += 1
    for device_id in device_ids:
        _latest_command[device_id] = _command_seq
    return _command_seq


def is_newest_command(device_id: str, command: int) -> bool:
    """Whether ``command`` is still the newest one sent to ``device_id``."""
    return _latest_command.get(device_id) == command


# Per blind: sends still in flight, the newest command's action, and the
# newest command whose send has returned ok. One guard for all three, since
# the sends run in worker threads.
_in_flight: Dict[str, int] = {}
_latest_action: Dict[str, CoverAction] = {}
_delivered: Dict[str, int] = {}
_send_guard = threading.Lock()

# Called from the sending thread with (device_id, action, ok, sent_at) once the
# newest command to a blind was delivered or failed; the position estimate listens.
delivery_listeners: List[Callable[[str, str, bool, Optional[float]], None]] = []


def _set_cover_outcome(device_id: str, action: CoverAction, command: int) -> BlindOutcome:
    started = clock()
    try:
        set_cover(device_id, action)
    except (TuyaCommandError, TuyaConfigError, TuyaDeviceNotFoundError) as exc:
        return BlindOutcome(device_id=device_id, ok=False, error=str(exc), command=command)
    # The blind acts on the frame, not on the end of the client's fixed wait for
    # the answer; counting back from the return also leaves out a slow connect.
    sent_at = max(started, clock() - COVER_SEND_WAIT_S)
    return BlindOutcome(device_id=device_id, ok=True, command=command, sent_at=sent_at)


def _send_newest(device_id: str, action: CoverAction, command: int) -> BlindOutcome:
    """Send ``action`` now, unless a newer command came first.

    Blocking: runs in a worker thread. It never waits for an older send to
    this blind: that call may hang while the blind travels, and a Stop
    queued behind it would land only once the run is over. An older send
    that returns after a newer command was delivered may have reached the
    blind last, so the newest command is re-sent.
    """
    with _send_guard:
        if not is_newest_command(device_id, command):
            logger.info(
                "ℹ️ Blind %s: %s dropped, a newer command superseded it", device_id, action
            )
            return BlindOutcome(device_id=device_id, ok=False, command=command, superseded=True)
        pending = _in_flight.get(device_id, 0)
        _in_flight[device_id] = pending + 1
        _latest_action[device_id] = action
    if pending:
        logger.info(
            "ℹ️ Blind %s: %s pre-empts %d send(s) still in flight", device_id, action, pending
        )
    try:
        outcome = _set_cover_outcome(device_id, action, command)
    finally:
        with _send_guard:
            _in_flight[device_id] -= 1
    with _send_guard:
        if outcome.ok and is_newest_command(device_id, command):
            _delivered[device_id] = command
        newest = _latest_command.get(device_id, command)
        reassert = newest != command and _delivered.get(device_id) == newest
        newest_action = _latest_action.get(device_id)
    if newest == command:
        for listener in delivery_listeners:
            listener(device_id, action, outcome.ok, outcome.sent_at)
    if reassert and newest_action is not None:
        _reassert_newest(device_id, newest_action, newest, overtaken=action)
    return outcome


def _reassert_newest(
    device_id: str, action: CoverAction, command: int, *, overtaken: CoverAction
) -> None:
    """Re-send the newest command after an older, overtaken send returned."""
    logger.info(
        "ℹ️ Blind %s: overtaken %s returned after %s was delivered, re-sending %s",
        device_id, overtaken, action, action,
    )
    result = _set_cover_outcome(device_id, action, command)
    if not result.ok:
        logger.warning(
            "⚠️ Blind %s: re-sending %s after an overtaken send failed: %s",
            device_id, action, result.error,
        )


async def send_blind(device_id: str, action: CoverAction, command: int) -> BlindOutcome:
    """Send one numbered command (:func:`note_blind_command`) to one blind."""
    return await run_in(ON_DEMAND, _send_newest, device_id, action, command)


def cover_device_ids() -> List[str]:
    """Every blind in ``devices.json``, deduplicated, in file order.

    A blind is any device with a cover-control DPS mapping — the same test
    ``GET /api/tuya`` uses for its ``has_cover`` flag.
    """
    seen: List[str] = []
    for info in list_devices():
        if info.cover_control_dps is not None and info.device_id and info.device_id not in seen:
            seen.append(info.device_id)
    return seen


async def move_blinds(
    action: CoverAction, device_ids: Optional[Iterable[str]] = None
) -> List[BlindOutcome]:
    """Send ``action`` to every blind in ``device_ids`` (default: all blinds).

    Raises :class:`ValueError` for an unknown action or a device id that is
    not a blind — a caller bug, distinct from a blind that is offline, which
    comes back as an ``ok=False`` outcome instead.
    """
    if action not in COVER_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(COVER_ACTIONS)}")
    known = cover_device_ids()
    targets = known if device_ids is None else list(dict.fromkeys(device_ids))
    unknown = [device_id for device_id in targets if device_id not in known]
    if unknown:
        raise ValueError(f"not a blind: {', '.join(unknown)}")

    command = note_blind_command(targets)
    outcomes = list(
        await asyncio.gather(*(send_blind(device_id, action, command) for device_id in targets))
    )
    failed = [o for o in outcomes if not o.ok and not o.superseded]
    if failed:
        logger.warning(
            "⚠️ Blind group %s: %d of %d blind(s) failed (%s)",
            action, len(failed), len(outcomes),
            "; ".join(f"{o.device_id}: {o.error}" for o in failed),
        )
    else:
        logger.info("✅ Blind group %s sent to %d blind(s)", action, len(outcomes))
    return outcomes


@dataclass(frozen=True)
class BlindRetryReport:
    """The final result of a move once its retries are over."""

    action: str
    # Each blind's last outcome: its first attempt, or its last retry.
    outcomes: List[BlindOutcome]
    # Attempts made per blind, the first one included.
    attempts: Dict[str, int]
    # Blinds whose retry a newer command superseded: neither moved nor failed.
    superseded: List[str]

    @property
    def moved(self) -> List[str]:
        return [o.device_id for o in self.outcomes if o.ok]

    @property
    def failed(self) -> List[str]:
        return [
            o.device_id for o in self.outcomes if not o.ok and o.device_id not in self.superseded
        ]

    @property
    def max_attempts(self) -> int:
        return max(self.attempts.values(), default=0)


async def retry_failed_blinds(
    action: CoverAction,
    outcomes: List[BlindOutcome],
    *,
    delays: Optional[Iterable[float]] = None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> BlindRetryReport:
    """Retry the failed blinds of a :func:`move_blinds` result on a backoff.

    Only the failed blinds are re-sent, after each delay in turn (default:
    :func:`retry_delays` for ``action``); a blind leaves the retry set as soon
    as it moves, and blinds that moved on the first attempt are never
    re-sent. A blind that has since received a newer command is dropped as
    superseded, never re-sent. ``sleep`` is injectable so tests drive the
    backoff with a fake clock.
    """
    final = {o.device_id: o for o in outcomes}
    attempts = {o.device_id: 1 for o in outcomes}
    superseded: List[str] = [o.device_id for o in outcomes if o.superseded]
    pending = [o for o in outcomes if not o.ok and not o.superseded]
    for delay in retry_delays(action) if delays is None else delays:
        if not pending:
            break
        await sleep(delay)
        results = await asyncio.gather(
            *(send_blind(o.device_id, action, o.command) for o in pending)
        )
        pending = []
        for result in results:
            if result.superseded:
                superseded.append(result.device_id)
                continue
            attempts[result.device_id] += 1
            final[result.device_id] = result
            if result.ok:
                logger.info(
                    "✅ Blind %s: %s sent on attempt %d",
                    result.device_id, action, attempts[result.device_id],
                )
            else:
                pending.append(result)
    return BlindRetryReport(
        action=action,
        outcomes=[final[o.device_id] for o in outcomes],
        attempts=attempts,
        superseded=superseded,
    )


# --------------------------------------------------------------- schedules
SCHEDULES_PATH = CONFIG_DIR / "blind_schedules.json"

SCHEDULE_ACTIONS: tuple[str, ...] = ("open", "close")
# When an entry may fire, judged from webhook presence at its fire time:
# always, only with at least one tracked person home, or only with nobody home.
PRESENCE_CONDITIONS: tuple[str, ...] = ("any", "home", "away")


@dataclass(frozen=True)
class BlindScheduleEntry(ScheduleCore):
    """One blind schedule entry: move ``targets`` when the shared core says.

    Its own fields are an up/down action, the blinds it moves (empty = every
    blind) and a presence condition.
    """

    action: str = "open"
    targets: Optional[List[str]] = None
    presence: str = "any"

    def __post_init__(self) -> None:
        super().__post_init__()
        object.__setattr__(self, "targets", list(self.targets or []))


def clean_schedule_entry(raw: Dict[str, Any], fallback_id: str) -> BlindScheduleEntry:
    """Coerce untrusted JSON/API data into a :class:`BlindScheduleEntry`."""
    action = str(raw.get("action") or "").strip().lower()
    presence = str(raw.get("presence") or "").strip().lower()
    targets_raw = raw.get("targets")
    targets = (
        list(dict.fromkeys(str(t).strip() for t in targets_raw if str(t).strip()))
        if isinstance(targets_raw, list)
        else []
    )
    return BlindScheduleEntry(
        **clean_core(raw, fallback_id, "08:00"),
        action=action if action in SCHEDULE_ACTIONS else "open",
        targets=targets,
        presence=presence if presence in PRESENCE_CONDITIONS else "any",
    )


def load_blind_schedules(path: Optional[Path] = None) -> List[BlindScheduleEntry]:
    """Return the persisted blind schedule list, or ``[]`` if absent."""
    target = Path(path) if path is not None else SCHEDULES_PATH
    return load_entry_list(target, clean_schedule_entry, "schedule")


def set_blind_schedules(
    raw_entries: List[Dict[str, Any]], path: Optional[Path] = None
) -> List[BlindScheduleEntry]:
    """Replace the whole schedule list with normalized entries and return it.

    A one-off saved after its time is stored switched off.
    """
    entries = switch_off_late_one_offs(
        clean_entry_list(raw_entries, clean_schedule_entry, "schedule"),
        load_blind_schedules(path),
    )
    target = Path(path) if path is not None else SCHEDULES_PATH
    save_entry_list(target, entries)
    return entries


def spend_blind_one_off(fired: BlindScheduleEntry) -> None:
    """Switch off the one-off ``fired``, unless it changed since it was read."""
    updated = spend_one_off(load_blind_schedules(), fired)
    if updated is not None:
        save_entry_list(SCHEDULES_PATH, updated)


def presence_allows(condition: str, people_states: Iterable[str]) -> Tuple[Optional[bool], str]:
    """Whether a presence ``condition`` holds for the household's states.

    Returns ``(True, why)`` / ``(False, why)``, or ``(None, why)`` when the
    answer is unknown — no tracked person at all — which a caller must treat
    as its own state, never as "nobody home".
    """
    if condition == "any":
        return True, "no presence condition"
    states = list(people_states)
    if not states:
        return None, "no tracked people, presence unknown"
    someone_home = any(state == "home" for state in states)
    if condition == "home":
        return someone_home, "someone is home" if someone_home else "nobody is home"
    return (not someone_home), "nobody is home" if not someone_home else "someone is home"


# ----------------------------------------------------------- alarm pairing
ALARM_PREFS_PATH = CONFIG_DIR / "blind_alarm.json"

# The panel action that is a FULL arm (``src.security.risco_client.ACTIONS``); a
# perimeter or partial arm leaves someone inside, so the blinds stay up.
_FULL_ARM_ACTION = "arm"


@dataclass(frozen=True)
class BlindAlarmPrefs:
    """The one visible switch for pairing the blinds with the automatic alarm."""

    follow_alarm: bool = False


def load_blind_alarm_prefs(path: Optional[Path] = None) -> BlindAlarmPrefs:
    """Saved pairing prefs, or the defaults (off) when absent."""
    return load_toggle_prefs(BlindAlarmPrefs, Path(path) if path is not None else ALARM_PREFS_PATH)


def save_blind_alarm_prefs(prefs: BlindAlarmPrefs, path: Optional[Path] = None) -> None:
    """Atomically persist the pairing prefs."""
    save_toggle_prefs(
        prefs, Path(path) if path is not None else ALARM_PREFS_PATH, log_label="blind alarm pairing"
    )


def schedule_day_window(
    entries: Iterable[BlindScheduleEntry], weekday: str
) -> Optional[Tuple[str, str]]:
    """The blinds' own day on ``weekday``: earliest Up to latest Down, as HH:MM.

    Taken from the enabled schedule entries for that weekday. ``None`` when
    the schedule does not define both an Up and a later Down for it. A one-off
    is an exception to the day, so it never defines one.
    """
    todays = [e for e in entries if e.enabled and not e.date and weekday in (e.days or [])]
    ups = sorted(e.time for e in todays if e.action == "open")
    downs = sorted(e.time for e in todays if e.action == "close")
    if not ups or not downs or downs[-1] <= ups[0]:
        return None
    return ups[0], downs[-1]


def is_daytime(
    now_local: datetime,
    entries: Iterable[BlindScheduleEntry],
    sun_elevation_deg: Optional[float],
) -> Tuple[Optional[bool], str]:
    """Whether ``now_local`` is daytime for the blinds, and why.

    The blinds schedule defines the day when it can (see
    :func:`schedule_day_window`); otherwise the sun being above the horizon
    does. ``(None, why)`` when neither is known — unknown, never "day".
    """
    window = schedule_day_window(entries, now_local.strftime("%a").lower()[:3])
    if window is not None:
        start, end = window
        hhmm = now_local.strftime("%H:%M")
        inside = start <= hhmm < end
        return inside, f"schedule day {start}-{end}"
    if sun_elevation_deg is not None:
        return sun_elevation_deg > 0, f"sun elevation {sun_elevation_deg:.1f} deg"
    return None, "no schedule day and no home location"


def alarm_blind_action(
    kind: str, action: str, *, enabled: bool, daytime: Optional[bool]
) -> Tuple[Optional[str], str]:
    """The blind move a *confirmed* automatic alarm decision calls for.

    ``close`` when everyone left and the panel armed FULL; ``open`` when the
    first person arrived and the panel disarmed, during daytime only. A
    perimeter arm (the kids-home override) or a partial arm moves nothing —
    someone is inside. Returns ``(action, why)``; ``action`` is ``None`` for
    "leave the blinds alone".
    """
    if not enabled:
        return None, "pairing is off"
    if kind == "arm":
        if action == _FULL_ARM_ACTION:
            return "close", "everyone left, alarm armed full"
        return None, f"alarm armed {action}, not full"
    if kind == "disarm":
        if daytime is True:
            return "open", "first arrival, alarm disarmed in daytime"
        if daytime is False:
            return None, "first arrival at night"
        return None, "first arrival, daytime unknown"
    return None, f"no blind move for {kind}"

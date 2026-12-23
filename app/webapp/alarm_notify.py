"""Record + (conditionally) notify on every alarm command the app issues.

Two entry points — :func:`record_alarm_action`, used by all three places that
change the RISCO alarm (the weekly schedule engine, the presence engine, and
manual actions), and :func:`perform_manual_alarm_action`, the one place the
two manual callers (the security route and the quick-action registry) issue
the command itself. :func:`record_alarm_action` does two things:

1. **Always** appends the command + its result to the local activity log
   (``logs/alarm.jsonl`` via :mod:`src.activity_log`) — the local alternative to
   the RISCO cloud event log. Manual actions are logged too.
2. **Conditionally** sends a Telegram message — only for *automatic* sources
   (schedule / presence), only when the matching toggle in
   :class:`AlarmNotifyPrefs` is on, and only when a notifier is configured. A
   delivery failure is logged and swallowed so it can never break an automation
   loop. Manual actions never notify (the user is already at the app).
   ``OUTCOME_BLOCKED`` notifies only when the caller keys it with a
   ``dedupe_key``: that is the persisted-episode alert (a presence block that
   outlived its dwell), sent under the ``error`` toggle. An unkeyed blocked
   row is expected, frequent noise and never notifies.

Persistent failures (an offline panel retried every poll) would otherwise spam:
errors and blocks carrying a ``dedupe_key`` notify **once per local day** per key. The
de-dupe state is persisted to ``logs/alarm_notify_dedupe.json`` so a tray
restart does not reset the counter mid-day. The command is still logged every
attempt, so the activity log shows the retries.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Callable, Dict, Optional
from weakref import WeakKeyDictionary

from app.webapp import read_snapshot
from app.webapp.blind_schedules import follow_alarm
from src._atomic_json import write_json_atomic
from src.activity_log import LOGS_DIR, append_activity
from src.notify import Notifier, NotifierError
from src.notify_config import build_alarm_notifier
from src.pools import BACKGROUND, run_in
from src.presence.presence_engine import note_manual_alarm_action
from src.security.alarm_notify_prefs import AlarmNotifyPrefs, load_alarm_notify_prefs
from src.security.risco_client import (
    RiscoCommandError,
    RiscoConfigError,
    SecurityState,
    control_system,
    fetch_security_state,
)

logger = logging.getLogger(__name__)

SOURCE_MANUAL = "manual"
SOURCE_SCHEDULE = "schedule"
SOURCE_PRESENCE = "presence"

OUTCOME_OK = "ok"
OUTCOME_ERROR = "error"
# A condition that stopped an automatic action from being *attempted* at all.
# Distinct from OUTCOME_ERROR, which means a command was sent
# and the panel rejected it - reporting a block as "FAILED" told the user a
# command had failed when none was ever issued. Notifies over Telegram only
# when keyed with a ``dedupe_key`` (a block that persisted past its dwell);
# always logged via append_activity(), same as every other outcome.
OUTCOME_BLOCKED = "blocked"
# The panel already reported the desired end state, so no command was ever
# issued - e.g. a nightly arm schedule firing while the panel is
# already armed, or a morning disarm schedule firing while it's already
# disarmed. Distinct from OUTCOME_OK (a command was sent and confirmed) and
# from OUTCOME_ERROR (a command was sent and the panel never confirmed it).
OUTCOME_ALREADY = "already"

# Backoff before giving up on confirming an arm/disarm action took effect - a
# rejected command or a mismatched read-back is often a transient RISCO
# cloud/panel lag, not a real failure. After the first command, each delay
# re-reads the panel via ``fetch_security_state()`` and, if the state is still
# unconfirmed, resends the command (a genuinely dropped command needs a fresh
# attempt). Only the final check is read-only: nothing is left to resend, so
# it just re-reads once more. Worst case before giving up: 210s.
CONFIRM_RETRY_DELAYS_S: tuple[int, ...] = (30, 60, 120)

# Per-day error-notify de-dupe: dedupe_key -> "YYYY-MM-DD".
# Persisted to disk so a tray restart does not re-fire the same-day alert.
_DEDUPE_PATH = LOGS_DIR / "alarm_notify_dedupe.json"

# Schedule and presence run as independent tasks on the webapp event loop. Keep
# one lock per loop so tests that create a fresh loop for each case do not reuse
# an asyncio primitive bound to a closed loop.
_AUTOMATIC_ACTION_LOCKS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = WeakKeyDictionary()


def automatic_alarm_action_lock() -> asyncio.Lock:
    """Return the current event loop's schedule/presence command lock."""

    loop = asyncio.get_running_loop()
    lock = _AUTOMATIC_ACTION_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _AUTOMATIC_ACTION_LOCKS[loop] = lock
    return lock


def _load_dedupe() -> Dict[str, str]:
    try:
        return json.loads(_DEDUPE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_dedupe(state: Dict[str, str]) -> None:
    try:
        write_json_atomic(_DEDUPE_PATH, state, indent=None)
    except OSError as exc:
        logger.warning("⚠️ Could not persist alarm de-dupe state: %s", exc)


_last_error_notify: Dict[str, str] = _load_dedupe()


def _verb(action: str) -> str:
    """Map a RISCO action to the arm/disarm axis used by the toggles + copy."""

    return "disarm" if action == "disarm" else "arm"


def action_took_effect(action: str, state: SecurityState) -> bool:
    """Whether a re-read ``SecurityState`` confirms the intent of ``action``.

    ``control_system()`` (``src.security.risco_client``) re-reads the panel after every
    command and returns the fresh state - this is the check that turns "the
    WebUI call didn't raise" into "the panel actually ended up armed/disarmed".
    A door/window left open when arming is the common way a command "succeeds"
    (no exception) but the panel silently stays disarmed or partially armed.

    ``partial`` and ``perimeter`` both confirm as either mode - the panel
    doesn't reliably distinguish which named group matched the configured
    letter, so treating them as interchangeable avoids false alerts.
    """

    if action == "disarm":
        return state.mode == "disarmed"
    if action == "arm":
        return state.mode == "armed"
    return state.mode in ("partial", "perimeter")


def alarm_action_already_satisfied(action: str, state: SecurityState) -> bool:
    """Whether the panel's *current* mode already satisfies ``action`` without
    issuing any command - used to skip a schedule fire that would
    just re-arm an already-armed panel, or re-disarm an already-disarmed one.

    Broader than :func:`action_took_effect` for arm-family actions only: a
    full ``armed`` mode also satisfies a ``partial``/``perimeter`` request -
    it's a superset - on top of the existing partial/perimeter
    interchangeability. An ``arm`` or ``disarm`` request still needs its own
    exact match, since downgrading either would be less secure than asked.
    """

    if action_took_effect(action, state):
        return True
    return action in ("partial", "perimeter") and state.mode == "armed"


async def _send(action: str) -> SecurityState:
    """``control_system``, then mark the alarm state and event snapshots dirty.

    Marked even when it raises: the panel may have taken the command.
    """
    try:
        return await control_system(action)
    finally:
        read_snapshot.invalidate("security", "security_events")


async def confirm_alarm_action(action: str) -> SecurityState:
    """Issue ``action``, retrying with backoff until confirmed or exhausted.

    Shared by the schedule engine and the presence automation so both retry
    identically. Sequence: issue the command once; on each backoff delay in
    :data:`CONFIRM_RETRY_DELAYS_S`, wait, then re-read state read-only
    (``fetch_security_state()``). If that still doesn't confirm and there is
    another retry left, resend the command - a genuinely dropped command
    needs a fresh attempt, a read-only wait alone won't fix it - before
    moving on to the next delay. The very last retry is a read-only
    confirmation only; once it fails there is nothing left to try, so we give
    up. Raises :class:`RiscoCommandError` with the last-seen error only once
    every retry is exhausted (~210s worst case: 30 + 60 + 120s).

    :class:`RiscoConfigError` (missing/invalid ``RISCO_USERNAME`` /
    ``RISCO_PASSWORD`` / ``RISCO_PIN``) is not retried at all - it means the
    panel was never even reachable, so waiting and resending can't change the
    outcome. It propagates immediately instead of being absorbed into the
    generic backoff loop and relabelled as a ``RiscoCommandError`` ~210s later.
    """

    error = "unknown error"

    async def _check(pending) -> Optional[SecurityState]:
        nonlocal error
        try:
            state = await pending
        except RiscoConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced only once every retry is exhausted
            error = str(exc)
            return None
        if action_took_effect(action, state):
            return state
        error = f"panel read back '{state.mode}' after {action}, not the expected state"
        return None

    confirmed = await _check(_send(action))
    if confirmed is not None:
        return confirmed

    delays = CONFIRM_RETRY_DELAYS_S
    for i, delay in enumerate(delays):
        logger.warning("⚠️ Alarm %s not confirmed yet - rechecking in %ds", action, delay)
        await asyncio.sleep(delay)
        confirmed = await _check(fetch_security_state())
        if confirmed is not None:
            return confirmed
        if i < len(delays) - 1:
            confirmed = await _check(_send(action))
            if confirmed is not None:
                return confirmed

    raise RiscoCommandError(error)


def _compose_message(
    source: str, action: str, outcome: str, error: Optional[str], detail: Optional[str]
) -> str:
    suffix = f" · {detail}" if detail else ""
    if outcome == OUTCOME_BLOCKED:
        # Nothing was attempted, so this must not read as a failed command.
        if action == "arm":
            return f"🚧 Alarm not armed Full — {source}{suffix}: {error or 'unknown reason'}"
        return (
            f"🚧 Automatic alarm {_verb(action)} on hold — {source}{suffix}: "
            f"{error or 'unknown reason'}"
        )
    if outcome == OUTCOME_ERROR:
        return (
            f"⚠️ Automatic alarm {_verb(action)} FAILED — {source}{suffix}: "
            f"{error or 'unknown error'}"
        )
    if outcome == OUTCOME_ALREADY:
        if _verb(action) == "disarm":
            return f"ℹ️ Alarm was already unset — {source}{suffix} (did you forget to arm it?)"
        return f"ℹ️ Alarm was already set — {source}{suffix}, nothing to do"
    if _verb(action) == "arm":
        return f"🔒 Alarm armed automatically — {source}{suffix}"
    return f"🔓 Alarm disarmed automatically — {source}{suffix}"


def _should_notify(
    prefs: AlarmNotifyPrefs, source: str, action: str, outcome: str, *, keyed: bool = False
) -> bool:
    if outcome == OUTCOME_BLOCKED:
        # An unkeyed block is per-tick noise. A keyed one is a block that
        # outlived its dwell, which the owner must hear about or they leave
        # home with the alarm off.
        return keyed and prefs.error
    if outcome == OUTCOME_ERROR:
        return prefs.error
    if outcome == OUTCOME_ALREADY:
        if _verb(action) == "disarm":
            return prefs.error  # reuse the existing "worth knowing" toggle
        return False  # goal already met — nothing to report, ever
    return bool(getattr(prefs, f"{source}_{_verb(action)}", False))


async def perform_manual_alarm_action(action: str, actor: Optional[str] = None) -> SecurityState:
    """Issue one manual arm/disarm/bypass-family command and record it uniformly.

    Shared by ``POST /api/security/{action}`` and the quick-action registry's
    alarm handlers — before this, the registry re-implemented the route's
    command step (``control_system``, ``note_manual_alarm_action``,
    :func:`record_alarm_action` on both outcomes) and the two copies had
    already diverged on it. Re-raises on failure after logging the error
    outcome, so the caller still maps the exception to its own HTTP response.
    Refreshing the security snapshot/cache is the caller's own concern (the
    route patches it with the read-back state here, the registry only
    invalidates it) and deliberately stays outside this helper.
    """
    try:
        state = await control_system(action)
    except Exception as exc:  # noqa: BLE001 — re-raised after logging, caller maps it
        await record_alarm_action(
            source=SOURCE_MANUAL, action=action, outcome=OUTCOME_ERROR,
            error=str(exc), actor=actor,
        )
        raise
    note_manual_alarm_action(action)
    # Manual actions are logged for the local activity record but never push a
    # notification — the user is already at the app.
    await record_alarm_action(
        source=SOURCE_MANUAL, action=action, outcome=OUTCOME_OK, actor=actor
    )
    # Coming home and disarming by hand (the PWA, a phone shortcut, a quick
    # action) must raise the blinds like the presence disarm does. Only a
    # disarm: a manual arm says nothing about who is inside. Never raises, and
    # runs after the alarm is recorded so it cannot change that outcome.
    if action == "disarm":
        await follow_alarm("disarm", action, source=SOURCE_MANUAL)
    return state


def _activity_record(
    source: str,
    action: str,
    outcome: str,
    error: Optional[str],
    detail: Optional[str],
    reason: Optional[str],
    actor: Optional[str],
    extra: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """The activity-log entry for one alarm command; empty fields are left out."""
    record: Dict[str, Any] = {
        "source": source,
        "action": action,
        "event": "unset" if _verb(action) == "disarm" else "set",
        "outcome": outcome,
    }
    if error:
        record["error"] = error
    if reason:
        record["reason"] = reason
    if detail:
        record["detail"] = detail
    if actor:
        record["actor"] = actor
    if extra:
        record.update(extra)
    return record


async def record_alarm_action(
    *,
    source: str,
    action: str,
    outcome: str,
    error: Optional[str] = None,
    detail: Optional[str] = None,
    reason: Optional[str] = None,
    actor: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    prefs_loader: Callable[[], AlarmNotifyPrefs] = load_alarm_notify_prefs,
    notifier_factory: Callable[[], Optional[Notifier]] = build_alarm_notifier,
) -> bool:
    """Log an alarm command and notify when policy allows.

    Args:
        source: one of ``manual`` / ``schedule`` / ``presence``.
        action: the RISCO action (``arm`` / ``disarm`` / ``partial`` / ``perimeter``).
        outcome: ``ok``, ``error`` (a command was sent and the panel rejected
            it), ``blocked`` (a condition stopped the action being
            attempted at all; worded like a block, not a failure, and
            notified over Telegram only when ``dedupe_key`` is set), or ``already`` (the panel
            already reported the desired end state, so no command was sent;
            an arm-family action never notifies, a disarm reads as a
            reminder rather than a failure).
        error: the failure/block text, carried verbatim into the message.
        detail: short human context (schedule time, presence reason) for the message.
        reason: stored in the activity log (not the message) for audit.
        actor: for ``source=manual`` only, which caller issued the command —
            ``webapp`` / ``ha`` / ``voice-pe``. Omitted for
            schedule/presence sources, which are already unambiguous.
        dedupe_key: when set, an ``error`` or ``blocked`` notifies at most once
            per local day per key; a ``blocked`` outcome notifies only with one.
        now / prefs_loader / notifier_factory: injection seams for tests.

    Returns:
        ``True`` only when a Telegram message was actually delivered this
        call — ``False`` for a manual source, a toggled-off preference, a
        same-day dedupe hit, a missing notifier, or a delivery failure.
        Callers that mark their own "already notified" bookkeeping
        must gate that marker on this return value, not on having merely
        reached the send attempt — see :func:`src.presence.presence_blocks.set_missing_block`.
    """

    append_activity(
        "alarm",
        _activity_record(source, action, outcome, error, detail, reason, actor, extra),
    )

    # Manual actions are logged but never push — the user is at the app.
    if source == SOURCE_MANUAL:
        return False

    prefs = prefs_loader()
    if not _should_notify(prefs, source, action, outcome, keyed=dedupe_key is not None):
        return False

    today = (now or datetime.now()).strftime("%Y-%m-%d")
    deduped = outcome in (OUTCOME_ERROR, OUTCOME_BLOCKED) and dedupe_key is not None
    if deduped:
        if _last_error_notify.get(dedupe_key) == today:
            return False

    notifier = notifier_factory()
    if notifier is None:
        return False
    try:
        # notifier.send_text is blocking network I/O called from an async tick
        # sharing uvicorn's single event loop — thread it off so a slow/failing
        # send can't stall the webapp.
        await run_in(BACKGROUND,
            notifier.send_text, _compose_message(source, action, outcome, error, detail)
        )
    except NotifierError as exc:  # delivery must never break the automation loop
        logger.warning("⚠️ Telegram alarm notification failed: %s", exc)
        return False

    logger.info("✅ Telegram alarm notification sent: %s/%s/%s", source, action, outcome)
    # Only mark the day as "already notified" once a send actually went
    # through - marking it beforehand (the old behaviour) meant an
    # unconfigured/failing notifier silently burned the day's one alert for
    # good, with no retry.
    if deduped:
        _last_error_notify[dedupe_key] = today
        _save_dedupe(_last_error_notify)
    return True


# --------------------------------------------------------------------------
# Panel events: intrusion (alarm triggered) + AC-power lost/restored. These are
# edge-triggered off the live RISCO SecurityState, polled by the presence loop.
# --------------------------------------------------------------------------

# Last-seen panel flags: intrusion / ac_lost -> True/False, or absent/None
# before ever observed. Persisted to disk (like the dedupe state above) so a
# tray restart doesn't re-hit the "first observation" no-alert branch below
# and silently forget an already-active condition — without persistence the
# tracker was in-memory only and reset to blank on every restart.
_SECURITY_STATE_PATH = LOGS_DIR / "alarm_security_state.json"


def _load_security_state() -> Dict[str, Optional[bool]]:
    try:
        raw = json.loads(_SECURITY_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"intrusion": None, "ac_lost": None}
    if not isinstance(raw, dict):
        return {"intrusion": None, "ac_lost": None}
    return {"intrusion": raw.get("intrusion"), "ac_lost": raw.get("ac_lost")}


def _save_security_state(state: Dict[str, Optional[bool]]) -> None:
    try:
        write_json_atomic(_SECURITY_STATE_PATH, state, indent=None)
    except OSError as exc:
        logger.warning("⚠️ Could not persist alarm security state: %s", exc)


# A condition already active the first time it's ever observed still just
# sets the baseline (no alert) — there's no prior value to compare against,
# so we can't tell whether it's new. See check_security_transitions().
_last_security: Dict[str, Optional[bool]] = _load_security_state()

_SECURITY_MESSAGES = {
    ("intrusion", True): "🚨 ALARM TRIGGERED at home",
    ("ac_lost", True): "⚠️ Alarm panel lost mains power (on backup battery)",
    ("ac_lost", False): "✅ Alarm panel mains power restored",
}


async def record_security_event(
    *,
    kind: str,
    active: bool,
    detail: Optional[str] = None,
    log_detail: Optional[str] = None,
    prefs_loader: Callable[[], AlarmNotifyPrefs] = load_alarm_notify_prefs,
    notifier_factory: Callable[[], Optional[Notifier]] = build_alarm_notifier,
) -> None:
    """Log a panel event (``intrusion`` / ``ac_lost``) and notify per its toggle.

    ``log_detail`` is persisted to the activity log only, never the Telegram
    copy — for the raw ``ongoing_alarm``/``memory_alarm`` flags,
    which are diagnosable-from-logs breadcrumbs, not something the owner needs
    on their phone at 🚨 time. ``detail`` (rare, e.g. a manual test note) goes
    to both, as before.
    """

    record: Dict[str, Any] = {"source": "panel", "event": kind, "active": active}
    if detail:
        record["detail"] = detail
    if log_detail:
        record["diagnostic"] = log_detail
    append_activity("alarm", record)

    prefs = prefs_loader()
    if not getattr(prefs, kind, False):
        return
    message = _SECURITY_MESSAGES.get((kind, active))
    if message is None:  # e.g. intrusion clearing — no all-clear message
        return
    if detail:
        message = f"{message} · {detail}"

    notifier = notifier_factory()
    if notifier is None:
        return
    try:
        # See record_alarm_action: blocking send, threaded off the event loop.
        await run_in(BACKGROUND, notifier.send_text, message)
    except NotifierError as exc:
        logger.warning("⚠️ Telegram security notification failed: %s", exc)
        return
    logger.info("✅ Telegram security notification sent: %s active=%s", kind, active)


async def check_security_transitions(
    *,
    intrusion: Optional[bool],
    ac_lost: bool,
    intrusion_detail: Optional[str] = None,
    state: Optional[Dict[str, Optional[bool]]] = None,
    prefs_loader: Callable[[], AlarmNotifyPrefs] = load_alarm_notify_prefs,
    notifier_factory: Callable[[], Optional[Notifier]] = build_alarm_notifier,
) -> None:
    """Compare current panel flags to the last seen and alert on transitions.

    Intrusion alerts only on its *onset* (no all-clear); AC-power alerts on both
    loss and restore. First observation of each flag just sets the baseline.

    ``intrusion`` is ``None`` when the panel's ``ongoing_alarm``/``memory_alarm``
    WebUI scrape came back unreadable this poll — a transient
    scrape hiccup must not be read as "the alarm cleared", or the *next*
    successful poll re-observing a still-latched, days-old ``memory_alarm``
    manufactures a bogus false→true onset. An unreadable poll is skipped
    entirely: the tracked state is left untouched rather than forced to a
    guessed value.
    """

    tracker = _last_security if state is None else state
    persist = state is None  # tests inject their own tracker — never touch disk for those
    log_details = {"intrusion": intrusion_detail}
    for kind, value in (("intrusion", intrusion), ("ac_lost", ac_lost)):
        if value is None:
            continue  # unreadable this poll — don't disturb the tracked state
        last = tracker.get(kind)
        if last == value:
            continue  # no change since the last known reading
        tracker[kind] = value
        if persist:
            _save_security_state(tracker)
        if last is None:
            # First-ever reading for this key — no prior value to compare
            # against, so this only records the baseline (see the module
            # comment above _last_security). Logged at INFO so a real
            # already-active-at-first-sight condition is at least visible in
            # webapp.log even though it doesn't alert.
            logger.info("ℹ️ Security tracker baseline set: %s=%s", kind, value)
            continue
        if kind == "intrusion" and value is False:
            continue  # intrusion cleared — not an alert
        await record_security_event(
            kind=kind,
            active=value,
            log_detail=log_details.get(kind),
            prefs_loader=prefs_loader,
            notifier_factory=notifier_factory,
        )

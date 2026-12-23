"""Background presence -> alarm automation consumer."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from dotenv import load_dotenv

from app.webapp import read_snapshot
from app.webapp._env import _env_bool, _env_int
from app.webapp._task_loop import run_loop
from app.webapp.alarm_notify import (
    OUTCOME_BLOCKED,
    OUTCOME_ERROR,
    OUTCOME_OK,
    SOURCE_PRESENCE,
    automatic_alarm_action_lock,
    check_security_transitions,
    confirm_alarm_action,
    record_alarm_action,
)
from app.webapp.alarm_scene_automation import consider_security_read
from app.webapp.blind_schedules import follow_alarm
from app.webapp.presence_refresher import PresenceDiagnosticsCache, get_cache
from app.webapp.security_override_automation import (
    consider_security_read as consider_security_override,
)
from src._schedule_store import StoreUnreadableError
from src.notify_config import notify_best_effort
from src.pools import BACKGROUND, run_in
from src.presence.presence_blocks import (
    mark_missing_block_attempted,
    mark_missing_block_notified,
    set_arm_block,
    set_missing_block,
)
from src.presence.presence_display_names import load_presence_display_names
from src.presence.presence_engine import (
    PresenceDecision,
    append_trigger_log,
    evaluate_alarm_decision,
    evaluate_arm_block,
    evaluate_missing_block,
    load_automation_config,
    load_kids_home_override,
    load_people,
    mark_decision_applied,
    mark_disarm_satisfied,
    remember_known_people,
    satisfied_disarm_key,
    set_kids_home_override,
)
from src.presence.presence_skip_away_arm import (
    clear_skip_away_arm_on_arrival,
    load_skip_away_arm_override,
    record_away_arm_skip,
)
from src.push_notifications import send_push
from src.security.risco_client import SecurityState, fetch_security_state

logger = logging.getLogger(__name__)

# Default staleness bound for the guardian-home read: a Find My fix older than
# a day says nothing about who is home now, so it must never hold the arm.
_GUARDIAN_HOME_STALE_AFTER_S_DEFAULT = 24 * 60 * 60

# How long an arm may wait for an unread guardian before the owner is told.
# Longer than one 15-minute iCloud refresh, so a single failed fetch heals
# without a message.
_GUARDIAN_READ_WAIT_S_DEFAULT = 20 * 60

# Floor between attempts to deliver that message when a send fails.
_UNREAD_NOTICE_RETRY_S = 5 * 60

# Why a guardian's read is not established, and what the owner is told about it.
_REASON_UNREAD = "unread"
_REASON_MISSING = "missing"
_REASON_AMBIGUOUS = "ambiguous"
_UNREAD_NOTICE_CAUSE = {
    _REASON_UNREAD: "Find My has not said whether the guardian is home",
    _REASON_MISSING: "the guardian's device was not found in Find My",
    _REASON_AMBIGUOUS: "more than one Find My device matches the guardian's name",
}


@dataclass(frozen=True)
class GuardianHomeConfig:
    """Which untracked household member(s) can hold the arm when home.

    Config-driven rather than a hardcoded name in source — the repo is public.
    ``names`` are matched against each iCloud entity's *effective* display
    name (the same ``presence_display_names`` override, or raw device name,
    the Presence list shows), case-insensitively.
    """

    names: tuple[str, ...] = ()
    stale_after_s: int = _GUARDIAN_HOME_STALE_AFTER_S_DEFAULT
    read_wait_s: int = _GUARDIAN_READ_WAIT_S_DEFAULT


@dataclass
class _UnreadWait:
    """The arm currently waiting for a guardian read: which departure, when
    its notice is due, and the reason last logged. In memory: a restart starts a
    new iCloud read, so it starts a new wait; a notice already sent is recorded
    in the state file."""

    key: str = ""
    notice_due: Optional[datetime] = None
    reason: str = ""


_UNREAD_WAIT = _UnreadWait()


def _load_guardian_home_config() -> GuardianHomeConfig:
    import os

    raw = os.getenv("PRESENCE_GUARDIAN_HOME_NAMES", "")
    names = tuple(name.strip() for name in raw.split(",") if name.strip())
    return GuardianHomeConfig(
        names=names,
        stale_after_s=max(
            60,
            _env_int(
                "PRESENCE_GUARDIAN_HOME_STALE_AFTER_S",
                _GUARDIAN_HOME_STALE_AFTER_S_DEFAULT,
            ),
        ),
        read_wait_s=max(
            0, _env_int("PRESENCE_GUARDIAN_READ_WAIT_S", _GUARDIAN_READ_WAIT_S_DEFAULT)
        ),
    )


def _entities_by_effective_label(cache: PresenceDiagnosticsCache) -> Dict[str, list]:
    """Index ``cache.entities`` by effective display name (lowercased).

    "Effective" = the ``presence_display_names`` override, falling back to the
    raw Find My device name — what :func:`_read_guardian` matches
    configured guardian names against.
    """

    names = load_presence_display_names()
    by_name: Dict[str, list] = {}
    for entity in cache.entities:
        label = (names.get(entity.entity_id) or entity.name or "").strip().lower()
        if label:
            by_name.setdefault(label, []).append(entity)
    return by_name


@dataclass(frozen=True)
class GuardianRead:
    """What Find My says about the configured guardians right now.

    ``home_name`` is a guardian confirmed home. ``unread_reason`` says why at
    least one guardian could not be read (a ``_REASON_*`` value), so "nobody
    home" is not established; it is never folded into away. Both unset: no
    guardian is home, or none is configured.
    """

    home_name: Optional[str] = None
    unread_reason: Optional[str] = None

    @property
    def unread(self) -> bool:
        return self.unread_reason is not None


def _read_guardian(
    cache: PresenceDiagnosticsCache,
    guardian_config: GuardianHomeConfig,
    *,
    at: datetime,
) -> GuardianRead:
    """Classify the configured guardians as home, not home or unread.

    Find My is the presence source only for a guardian — a household member
    with no webhook Shortcut at all, only an iCloud/Find My family-sharing
    entity. A Shortcut person's Find My read is display-only and never reaches
    the engine.

    Unread: the guardian's entity carries no location, is absent from the read
    (``missing`` once every account answered), or shares its name with another
    entity (``ambiguous``). None of these says the guardian left. A fix older
    than ``guardian_config.stale_after_s`` (default 24h) is not home: it must
    not hold the arm forever. With several unread guardians the first one's
    reason is kept.
    """

    if not guardian_config.names:
        return GuardianRead()
    complete = cache.refreshed_at is not None and cache.reason == "ok"
    unread_reason: Optional[str] = None
    by_name = _entities_by_effective_label(cache)
    for name in guardian_config.names:
        matches = by_name.get(name.strip().lower(), [])
        if len(matches) > 1:
            unread_reason = unread_reason or _REASON_AMBIGUOUS
            continue
        if not matches:
            unread_reason = unread_reason or (
                _REASON_MISSING if complete else _REASON_UNREAD
            )
            continue
        entity = matches[0]
        if entity.at_home is None or entity.last_seen is None:
            unread_reason = unread_reason or _REASON_UNREAD
            continue
        age_s = (at - entity.last_seen.astimezone(timezone.utc)).total_seconds()
        if entity.at_home and age_s < guardian_config.stale_after_s:
            return GuardianRead(home_name=name)
    return GuardianRead(unread_reason=unread_reason)


def _skip_away_arm_or_off() -> bool:
    """The "Don't arm when away" flag, read as off when the store is unreadable.

    Off is the safe way to be wrong: a broken read must never stop an arm.
    """

    try:
        return load_skip_away_arm_override()
    except StoreUnreadableError as exc:
        logger.warning("⚠️ Don't arm when away unreadable, arming as usual: %s", exc)
        return False


def _evaluate_current_decision(
    security_mode: str,
    known_person_ids: tuple[str, ...] = (),
    guardian: GuardianRead = GuardianRead(),
) -> Optional[PresenceDecision]:
    """Load current presence inputs and evaluate one alarm decision."""

    config = load_automation_config()
    if not config.auto_arm_enabled and not config.auto_disarm_enabled:
        return None
    # Deliberately NOT filtered by src.presence.presence_hidden: that flag is a UI-only
    # "declutter the Presence list" toggle (mirrors security_hidden) and must
    # never narrow who the arm/disarm decision considers - hiding
    # one tracked person previously made the automation blind to them while
    # still acting on the rest (e.g. arming while they're genuinely still in).
    people = list(load_people().values())
    if not people:
        logger.warning("⚠️ Presence automation skipped: no tracked people in presence_state.json")
        return None
    return evaluate_alarm_decision(
        people,
        security_mode=security_mode,
        config=config,
        at=datetime.now(timezone.utc),
        override_perimeter=load_kids_home_override(),
        known_person_ids=known_person_ids,
        guardian_home_name=guardian.home_name,
        guardian_unread=guardian.unread,
        skip_away_arm=_skip_away_arm_or_off(),
    )


def _sync_arm_block_diagnostic(
    security_mode: str,
    known_person_ids: tuple[str, ...] = (),
) -> None:
    """Update the persisted "why hasn't auto-arm fired" note shown in Settings.

    Runs every tick — it only reads local config/state, never RISCO — and logs
    once per distinct blocking episode. It never notifies: someone still home
    while another person left is the normal state of a partly-occupied house.
    """

    config = load_automation_config()
    people = list(load_people().values())
    block = evaluate_arm_block(
        people,
        security_mode=security_mode,
        config=config,
        known_person_ids=known_person_ids,
    )
    observed = set_arm_block(block)
    if block is None:
        if observed.changed:
            logger.info("✅ Auto-arm block cleared")
        return
    if observed.changed:
        logger.info(
            "ℹ️ Auto-arm blocked: %s still reported home since %s",
            ", ".join(block.blocking_person_ids),
            block.since.isoformat(),
        )


async def _sync_missing_block_diagnostic(
    known_person_ids: tuple[str, ...] = (),
) -> None:
    """Alert when a roster member with no presence record is blocking automation.

    Every decision refuses to act while someone the roster knows has vanished
    from the state file, so without this alert arm/disarm would stop with no
    trace anywhere.
    """

    config = load_automation_config()
    people = list(load_people().values())
    block = evaluate_missing_block(
        people, config=config, known_person_ids=known_person_ids
    )
    observed = set_missing_block(block, dwell_s=config.arm_block_notify_after_s)
    if block is None:
        if observed.changed:
            logger.info("✅ Missing-presence block cleared")
        return
    reason = (
        f"{', '.join(block.missing_person_ids)} has no presence record at all "
        "— tracked by the roster but absent from presence_state.json"
    )
    if observed.changed:
        logger.info("ℹ️ Auto-arm/disarm blocked: %s", reason)
    if not observed.notify:
        return
    # Stamp the attempt before sending, regardless of outcome, so a declined
    # or failed send backs off for the retry cooldown instead of retrying on
    # every ~10s poll tick.
    mark_missing_block_attempted(block.key)
    # The block key names only who, so the episode start keeps a second
    # same-day episode for the same person from hitting the per-day dedupe.
    since = (observed.first_seen or datetime.now(timezone.utc)).isoformat()
    sent = await record_alarm_action(
        source=SOURCE_PRESENCE,
        action="arm",
        outcome=OUTCOME_BLOCKED,
        error=f"{reason} (since {since})",
        dedupe_key=f"presence:missing_blocked:{block.key}:{since}",
    )
    if sent:
        logger.info("ℹ️ Missing-presence alert sent: %s", block.key)
        mark_missing_block_notified(block.key)
    else:
        logger.info(
            "ℹ️ Missing-presence alert not delivered: %s — error toggle off, no "
            "notifier, same-day duplicate or send failure; retrying after cooldown",
            block.key,
        )


def _consume_satisfied_disarm(
    security_mode: str,
    known_person_ids: tuple[str, ...] = (),
) -> None:
    """Retire an arrival that the panel being already disarmed made moot.

    Cheap and local — reads config/presence state only, never RISCO — so it
    rides the same tick as everything else. Without it the arrival sits pending
    and disarms the *next* arm, however many hours later that is.
    """

    config = load_automation_config()
    people = list(load_people().values())
    if not people:
        return
    key = satisfied_disarm_key(
        people,
        security_mode=security_mode,
        config=config,
        at=datetime.now(timezone.utc),
        known_person_ids=known_person_ids,
    )
    if key is None:
        return
    mark_disarm_satisfied(key)
    logger.info("ℹ️ Retired already-satisfied disarm arrival %s", key)


def _clear_skip_away_arm_on_arrival() -> None:
    """Turn "Don't arm when away" off once someone comes home after it was set.

    So it never outlives one away/return cycle: without this, an override set
    while people were home stayed on through every return until the house was
    next empty, however many days later. Local reads and one save, no RISCO.
    """

    people = list(load_people().values())
    try:
        person = clear_skip_away_arm_on_arrival(people)
    except (StoreUnreadableError, OSError) as exc:
        logger.warning(
            "⚠️ Don't arm when away arrival clear could not be saved; clear not confirmed, "
            "retrying next tick: %s",
            exc,
        )
        return
    if person is not None:
        logger.info(
            "ℹ️ Don't arm when away cleared — %s arrived home at %s",
            person.person_id,
            person.state_since.isoformat(),
        )


async def _notify_guardian_hold(guardian_name: str) -> None:
    """Best-effort Telegram message for a guardian-home arm hold.

    Bypasses ``record_alarm_action``'s composer on purpose: this isn't an
    alarm-command outcome (no command was ever attempted), and unlike
    ``OUTCOME_BLOCKED`` it must always reach Telegram — the stuck-presence
    block's "never notify, it's frequent noise" rule doesn't apply
    here, this is a one-off-per-departure explanation the household asked
    for.
    """

    text = (
        f"🏠 Mom and dad are away, {guardian_name} is home — not arming, "
        "since someone is home."
    )
    await notify_best_effort(text, label="Guardian-hold")


async def _wait_for_guardian_read(
    decision: PresenceDecision, reason: str, read_wait_s: int
) -> None:
    """Hold an arm whose guardian read is not established; tell the owner past the bound.

    Never arms, however long the wait: only a read can say the house is empty.
    The decision is recorded once the message is out, which ends the notices for
    this departure while leaving its arm pending for a later read.
    """

    now = datetime.now(timezone.utc)
    if _UNREAD_WAIT.key != decision.key or _UNREAD_WAIT.notice_due is None:
        _UNREAD_WAIT.key = decision.key
        _UNREAD_WAIT.notice_due = now + timedelta(seconds=read_wait_s)
        _UNREAD_WAIT.reason = ""
        _append_decision_trigger_log(decision, "deferred")
    if _UNREAD_WAIT.reason != reason:
        _UNREAD_WAIT.reason = reason
        logger.info(
            "🛡️ arm deferred: guardian presence not established (%s), notice due %s",
            reason,
            _UNREAD_WAIT.notice_due.isoformat(),
        )
    if now < _UNREAD_WAIT.notice_due:
        return
    logger.warning("⚠️ Arm still deferred past the bound: guardian presence %s", reason)
    sent = await notify_best_effort(
        f"⚠️ Everyone left, but {_UNREAD_NOTICE_CAUSE[reason]}, "
        "so the alarm was not armed. If the house is empty, arm it yourself. It "
        "arms on its own only once Find My shows nobody home.",
        label="Guardian-unread",
    )
    if not sent:
        _UNREAD_WAIT.notice_due = now + timedelta(seconds=_UNREAD_NOTICE_RETRY_S)
        return
    mark_decision_applied(decision, "not armed")
    _append_decision_trigger_log(decision, "not armed")


async def _notify_away_arm_skip(kids_home_cleared: bool) -> None:
    """Best-effort Telegram line for a skipped away-arm, on the guardian-hold path.

    Like the guardian hold, no alarm command was attempted, so it bypasses
    ``record_alarm_action``'s composer and always reaches Telegram.
    """

    text = (
        "🏠 Everyone left, but Don't arm when away was on, so the alarm was not "
        "armed. The override is now off; the next time everyone leaves, the "
        "house arms normally."
    )
    if kids_home_cleared:
        text += " Kids home was reset too."
    await notify_best_effort(text, label="Away-arm skip")


async def _apply_away_arm_skip(decision: PresenceDecision) -> None:
    """Record a skipped away-arm, clear the overrides, log and notify.

    A save that fails sends nothing and arms nothing: the key stays pending and
    the override stays on, so the next tick retries the skip. Arming instead
    would ignore an override that was read successfully, with people inside.
    """

    try:
        kids_home_cleared = record_away_arm_skip(decision.key)
    except (StoreUnreadableError, OSError) as exc:
        logger.warning(
            "⚠️ Don't arm when away skip could not be saved; clear not confirmed, "
            "retrying next tick: %s",
            exc,
        )
        return
    logger.info(
        "🛑 Presence automation skipped away-arm — Don't arm when away was on; override now off%s",
        " (Kids home reset too)" if kids_home_cleared else "",
    )
    _append_decision_trigger_log(decision, "skipped")
    await _notify_away_arm_skip(kids_home_cleared)


async def _apply_non_command_decision(
    decision: PresenceDecision, guardian: GuardianRead, read_wait_s: int
) -> bool:
    """Apply a decision that sends no RISCO command; ``False`` for arm/disarm.

    The guardian hold, the guardian wait and the away-arm skip never reach the confirm/lock
    machinery or the blinds.
    """

    if decision.kind == "guardian_hold":
        mark_decision_applied(decision, "held")
        logger.info("🏠 Presence automation holding arm — %s", decision.reason)
        await _notify_guardian_hold(guardian.home_name)
        _append_decision_trigger_log(decision, "held")
        return True
    if decision.kind == "guardian_unread":
        await _wait_for_guardian_read(
            decision, guardian.unread_reason or _REASON_UNREAD, read_wait_s
        )
        return True
    if decision.kind == "skip_arm":
        await _apply_away_arm_skip(decision)
        return True
    return False


async def _alert_on_panel_events(security: SecurityState) -> None:
    """Feed one security read to the panel-event alerts, scene capture and override.

    Panel-event alerts (intrusion / AC-power lost-restored) ride on this loop's
    one security read and fire regardless of the presence auto-arm toggle —
    those alerts must not depend on auto-arm being enabled. This is the only
    *unconditional* reader of RISCO state, and it reads through the
    ``/api/security`` snapshot: while that endpoint is watched its 10 s tick
    answers this loop too, and an unwatched app logs in to RISCO only when the
    snapshot passes its ``max_age_s``. Each read is a full cloud and WebUI
    login, so a further independent poller would risk the cloud's
    third-party rate limit; intrusion/AC alerts therefore require this task to
    be running (PRESENCE_AUTOMATION_ENGINE_ENABLED, default on).
    """
    ongoing, memory = security.ongoing_alarm, security.memory_alarm
    # None,None means the RISCO WebUI scrape that backs these two flags came
    # back unreadable this poll — not "no alarm" (a transient
    # scrape hiccup was mistaken for the alarm clearing, so the *next*
    # successful poll re-observing a still-latched, days-old memory_alarm
    # manufactured a false→true "new" intrusion and paged for nothing).
    intrusion = None if ongoing is None and memory is None else bool(ongoing or memory)
    await check_security_transitions(
        intrusion=intrusion,
        ac_lost=bool(security.ac_lost),
        intrusion_detail=f"ongoing_alarm={ongoing} memory_alarm={memory}",
    )
    # Same single read drives the alarm-triggered camera scene capture + AI
    # verdict: cheap edge detection here, heavy capture/vision work
    # dispatched as a detached task so it never blocks this poll.
    scene_scans = consider_security_read(security)
    # ...and the configurable per-detector auto-bypass-after-N-repeats override
    # — runs every tick (not just while an alarm is active) so it
    # also catches the arm event that restores a previously bypassed zone.
    consider_security_override(join_scan=bool(scene_scans))


def _append_decision_trigger_log(decision, outcome: str) -> None:
    """One trigger-log line for a presence decision and how it ended."""
    append_trigger_log(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "consumer": "alarm",
            "event": decision.kind,
            "action": decision.action,
            "reason": decision.reason,
            "transition_at": decision.transition_at.isoformat(),
            "outcome": outcome,
        }
    )


async def _report_decision_result(decision, failure: Optional[Exception]) -> None:
    """Push, log and notify the result of one applied presence decision."""
    if failure is None:
        logger.info("✅ Presence automation %s -> %s", decision.reason, decision.action)
        # send_push is blocking network I/O (one pywebpush HTTP POST per
        # subscription) and this tick shares uvicorn's single event loop —
        # thread it off so a slow/failing push can't stall the webapp.
        await run_in(BACKGROUND,
            send_push, "Presence automation", f"{decision.reason}: {decision.action}"
        )
        await record_alarm_action(
            source=SOURCE_PRESENCE,
            action=decision.action,
            outcome=OUTCOME_OK,
            detail=decision.reason,
        )
        # The blinds follow a *confirmed* arm/disarm when the
        # Blinds card's switch is on. Never raises, and runs after the
        # alarm is recorded so it cannot change that outcome.
        await follow_alarm(decision.kind, decision.action)
    else:
        logger.warning("⚠️ Presence automation action failed: %s", failure)
        # Failure leaves the decision un-applied, so the loop retries every tick;
        # de-dupe the alert to once per day per presence transition kind.
        await record_alarm_action(
            source=SOURCE_PRESENCE,
            action=decision.action,
            outcome=OUTCOME_ERROR,
            error=str(failure),
            detail=decision.reason,
            dedupe_key=f"presence:{decision.kind}",
        )


async def tick() -> None:
    """Alert on panel events, then evaluate one presence transition."""

    security = await read_snapshot.read_fresh("security", fetch_security_state)
    await _alert_on_panel_events(security)

    # An untracked household member (e.g. "Nonna") who has no webhook
    # Shortcut, so Find My is their presence source — computed once per tick,
    # snapshot reused (not re-fetched) for the coordinated re-check inside the
    # lock below.
    guardian_config = _load_guardian_home_config()
    guardian = _read_guardian(get_cache(), guardian_config, at=datetime.now(timezone.utc))
    if not guardian.unread:
        # A later outage in the same departure is a new wait.
        _UNREAD_WAIT.key = ""

    # The roster is a union of everyone ever seen — refreshed here
    # so a person who reports in for the first time is known from that tick on,
    # and written only when it actually grows. It can never shrink, which is
    # the whole point: a state file that loses a record now shrinks *against*
    # something, instead of quietly redefining who "everyone" means.
    known_person_ids = remember_known_people(load_people().keys())

    _sync_arm_block_diagnostic(security.mode, known_person_ids)
    await _sync_missing_block_diagnostic(known_person_ids)
    _consume_satisfied_disarm(security.mode, known_person_ids)
    _clear_skip_away_arm_on_arrival()

    decision = _evaluate_current_decision(
        security.mode, known_person_ids, guardian
    )
    if decision is None:
        return

    if await _apply_non_command_decision(decision, guardian, guardian_config.read_wait_s):
        return

    outcome = "started"
    failure: Optional[Exception] = None
    async with automatic_alarm_action_lock():
        # The first read may have raced a schedule while waiting for this lock.
        # Re-read both the panel and persisted presence/command timestamps before
        # acting so a decision is never applied from a stale snapshot. A forced
        # read, installed in the shared snapshot so the endpoint sees it too.
        security = await read_snapshot.refresh("security", fetch_security_state)
        refreshed_decision = _evaluate_current_decision(
            security.mode, known_person_ids, guardian
        )
        # A re-check that now yields a non-command decision (the override was
        # switched on while waiting) is stale too; the next tick applies it.
        if refreshed_decision is None or refreshed_decision.kind not in ("arm", "disarm"):
            logger.info(
                "ℹ️ Presence automation skipped stale %s decision after coordinated re-check",
                decision.kind,
            )
            return
        decision = refreshed_decision
        try:
            updated = await confirm_alarm_action(decision.action)
            outcome = updated.mode
        except Exception as exc:  # noqa: BLE001
            outcome = f"error: {exc}"
            failure = exc
        else:
            # Bookkeeping only — deliberately outside the block above.
            # Both calls read `presence_state.json`, and a store that is
            # momentarily unreadable must not turn a command the panel actually
            # accepted into a Telegram alert claiming it failed. The un-recorded
            # key means the next tick re-issues the same action, which is the
            # safe way to be wrong here.
            try:
                mark_decision_applied(decision, outcome)
                # Someone arrived and the system disarmed: clear the transient
                # kids-home override so the next away-cycle defaults back to a
                # full arm.
                if decision.kind == "disarm":
                    set_kids_home_override(False)
            except StoreUnreadableError as exc:
                logger.warning(
                    "⚠️ Presence %s applied (%s) but could not be recorded: %s",
                    decision.kind,
                    outcome,
                    exc,
                )

    try:
        await _report_decision_result(decision, failure)
    finally:
        _append_decision_trigger_log(decision, outcome)


async def _run(interval_s: int) -> None:
    await run_loop(
        tick,
        interval_s,
        logger=logger,
        name="Presence alarm automation",
        start_msg="🛡️ Presence alarm automation started (poll %ds)" % interval_s,
        tick_fail_msg="⚠️ Presence automation tick failed: %s",
    )


def start_presence_automation() -> Optional[asyncio.Task]:
    """Start the presence automation task; config defaults make it a no-op."""

    load_dotenv(override=True)
    if not _env_bool("PRESENCE_AUTOMATION_ENGINE_ENABLED", True):
        logger.info("ℹ️ Presence automation engine disabled")
        return None
    interval_s = max(5, _env_int("PRESENCE_AUTOMATION_POLL_INTERVAL_S", 10))
    return asyncio.create_task(_run(interval_s), name="presence-automation")

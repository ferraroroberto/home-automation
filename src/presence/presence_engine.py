"""Webhook-backed presence state and alarm-transition decisions.

Automation decisions come only from explicit home/away webhooks keyed by
stable person ids: a person's last Shortcut report is their state, however long
ago it landed, because the Shortcut is edge-triggered (no heartbeat) and an old
report is simply someone who stayed put. iCloud/Find My never overrides it; the
caller reads Find My only for the untracked guardian (``guardian_home_name``).
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from src._schedule_store import StoreUnreadableError, read_json, save_json
from src.presence.presence_roster import remember_people, roster_path_for
from src.runtime_files import CONFIG_DIR

STATE_PATH = CONFIG_DIR / "presence_state.json"
AUTOMATION_PATH = CONFIG_DIR / "presence_automation.json"
TRIGGER_LOG_PATH = Path(__file__).resolve().parents[2] / "logs" / "presence_triggers.jsonl"

logger = logging.getLogger(__name__)

VALID_STATES = frozenset({"home", "away"})


@dataclass(frozen=True)
class PersonPresence:
    """One webhook-backed person's latest confirmed state.

    ``updated_at`` is the last-seen heartbeat (advances on every webhook ping,
    so the "Stale" chip stays honest). ``state_since`` is the timestamp of the
    last *state change* — it does NOT move on same-state pings, so the alarm
    transition keys are stable. Defaulting it to ``updated_at`` keeps older
    persisted records (and direct constructions) working unchanged.
    """

    person_id: str
    state: str
    updated_at: datetime
    source: str = "webhook"
    state_since: Optional[datetime] = None

    def __post_init__(self) -> None:
        if self.state_since is None:
            object.__setattr__(self, "state_since", self.updated_at)


@dataclass(frozen=True)
class PresenceAutomationConfig:
    """Alarm automation knobs persisted in ``config/presence_automation.json``."""

    auto_arm_enabled: bool = False
    arm_away_after_s: int = 900
    # Display only: past this age a Shortcut person shows the "Stale" chip. It
    # never gates a decision — see the module docstring.
    stale_after_s: int = 3600
    auto_disarm_enabled: bool = False
    arm_action: str = "arm"
    disarm_action: str = "disarm"
    # Oldest arrival an auto-disarm may still act on. ``<= 0``
    # disables the bound. See `evaluate_alarm_decision` for why this is a
    # disarm-only knob.
    disarm_max_age_s: int = 900
    # How long a missing-record block must persist before it is worth paging
    # about, so a state file caught mid-rewrite never alerts. ``0`` notifies
    # immediately.
    arm_block_notify_after_s: int = 900


@dataclass(frozen=True)
class PresenceDecision:
    """One action the alarm consumer should attempt."""

    kind: str
    action: str
    key: str
    reason: str
    transition_at: datetime


@dataclass(frozen=True)
class PresenceBlock:
    """Diagnostic: identifies who is keeping an otherwise-eligible auto-arm
    from firing. A tracked person's presence can get stuck
    ``home`` indefinitely (their device's "leave" webhook never fires, even
    while its "arrive" heartbeat keeps pinging) - from the engine's own
    perspective that is indistinguishable from them genuinely still being
    home, so it correctly refuses to arm. This surfaces *that* state in the
    Presence automation note so a human can tell the difference.
    """

    key: str
    blocking_person_ids: tuple[str, ...]
    since: datetime


def now_utc() -> datetime:
    """Current timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _load_state(path: Optional[Path] = None) -> Dict[str, Any]:
    raw = read_json(Path(path) if path is not None else STATE_PATH, {})
    return raw if isinstance(raw, dict) else {}


def _save_state(data: Dict[str, Any], path: Optional[Path] = None) -> None:
    save_json(Path(path) if path is not None else STATE_PATH, data)


def _roster_path(path: Optional[Path] = None) -> Path:
    """The roster beside the state file this module is actually using.

    Resolving it through ``STATE_PATH`` rather than the roster's own default is
    what keeps the two stores together: anything that redirects presence state
    — a test, a worktree's copied config — redirects the roster with it, and
    can never reach the real household's file.
    """

    return roster_path_for(Path(path) if path is not None else STATE_PATH)


def remember_known_people(person_ids: Iterable[str]) -> Tuple[str, ...]:
    """Union ``person_ids`` into the roster, returning the full known set."""

    return remember_people(person_ids, _roster_path())


def load_people(path: Optional[Path] = None) -> Dict[str, PersonPresence]:
    """Return webhook-backed people keyed by person id."""

    raw_people = _load_state(path).get("people", {})
    if not isinstance(raw_people, dict):
        return {}
    people: Dict[str, PersonPresence] = {}
    for person_id, raw in raw_people.items():
        if not isinstance(raw, dict):
            continue
        state = str(raw.get("state") or "")
        updated_at = _parse_dt(raw.get("updated_at"))
        if state not in VALID_STATES or updated_at is None:
            continue
        # Older records predate state_since — fall back to updated_at for them.
        state_since = _parse_dt(raw.get("state_since")) or updated_at
        people[str(person_id)] = PersonPresence(
            person_id=str(person_id),
            state=state,
            updated_at=updated_at,
            source=str(raw.get("source") or "webhook"),
            state_since=state_since,
        )
    return people


def set_person_state(
    person_id: str,
    state: str,
    *,
    at: Optional[datetime] = None,
    source: str = "webhook",
    path: Optional[Path] = None,
) -> PersonPresence:
    """Persist one confirmed person state from a webhook."""

    clean_id = person_id.strip()
    clean_state = state.strip().lower()
    if not clean_id:
        raise ValueError("person_id is required")
    if clean_state not in VALID_STATES:
        raise ValueError("state must be 'home' or 'away'")
    stamp = (at or now_utc()).astimezone(timezone.utc)
    raw = _load_state(path)
    people = raw.get("people")
    if not isinstance(people, dict):
        people = {}
    # state_since moves only on a real state change; a same-state ping refreshes
    # the heartbeat (updated_at) but keeps the original transition timestamp, so
    # the alarm transition keys don't churn (else a scheduled arm gets undone by
    # the next presence ping). A brand-new person starts state_since = now.
    prior = people.get(clean_id)
    prior_state = prior.get("state") if isinstance(prior, dict) else None
    if prior_state == clean_state:
        state_since = (
            _parse_dt(prior.get("state_since"))
            or _parse_dt(prior.get("updated_at"))
            or stamp
        )
    else:
        state_since = stamp
    people[clean_id] = {
        "state": clean_state,
        "updated_at": _iso(stamp),
        "state_since": _iso(state_since),
        "source": source,
    }
    raw["people"] = people
    _save_state(raw, path)
    # The roster is what lets the engine notice this person going *missing*
    # later, so it has to learn them at the same moment their
    # state does — beside whichever state file this call actually wrote.
    #
    # Guarded because the state write above has already landed: raising here
    # would fail the webhook for a change that succeeded, and HA's rest_command
    # would read that as a lost update. The automation tick unions the roster
    # every round anyway, so the registration is picked up within ~10s.
    try:
        remember_people([clean_id], _roster_path(path))
    except StoreUnreadableError as exc:
        logger.warning("⚠️ Could not register %s in the presence roster: %s", clean_id, exc)
    return PersonPresence(clean_id, clean_state, stamp, source, state_since=state_since)


def _int_or(value: Any, fallback: int) -> int:
    """Coerce untrusted JSON to an int, falling back on null/garbage."""

    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def load_automation_config(path: Optional[Path] = None) -> PresenceAutomationConfig:
    """Return persisted presence automation config, defaulting safely off."""

    raw = read_json(Path(path) if path is not None else AUTOMATION_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    if "auto_arm_enabled" in raw or "auto_disarm_enabled" in raw:
        auto_arm_enabled = bool(raw.get("auto_arm_enabled", False))
        auto_disarm_enabled = bool(raw.get("auto_disarm_enabled", False))
    else:
        # Legacy shape: one master `enabled` flag gated both directions, with
        # `disarm_on_arrival` as a sub-flag only meaningful while it was on.
        # Migrate on read so an old persisted file keeps behaving the same
        # way it always did; the file itself is rewritten to the new shape
        # the next time the user saves a change.
        legacy_enabled = bool(raw.get("enabled", False))
        auto_arm_enabled = legacy_enabled
        auto_disarm_enabled = legacy_enabled and bool(raw.get("disarm_on_arrival", True))
    return PresenceAutomationConfig(
        auto_arm_enabled=auto_arm_enabled,
        arm_away_after_s=max(0, int(raw.get("arm_away_after_s", 900) or 0)),
        stale_after_s=max(60, int(raw.get("stale_after_s", 3600) or 3600)),
        auto_disarm_enabled=auto_disarm_enabled,
        arm_action=str(raw.get("arm_action") or "arm"),
        disarm_action=str(raw.get("disarm_action") or "disarm"),
        # An absent *or malformed* key must fall back to the bounded default,
        # never to "unbounded" — a config written before the bound existed, or one with a
        # null/garbage value, is exactly the case the bound exists to protect.
        # (The neighbouring `int(... or 0)` idiom would turn a null into 0,
        # which here means *disabled* — the wrong direction for a safety bound.)
        disarm_max_age_s=_int_or(raw.get("disarm_max_age_s"), 900),
        arm_block_notify_after_s=max(0, _int_or(raw.get("arm_block_notify_after_s"), 900)),
    )


def save_automation_config(
    config: PresenceAutomationConfig, path: Optional[Path] = None
) -> None:
    """Persist presence automation config."""

    save_json(Path(path) if path is not None else AUTOMATION_PATH, asdict(config))


def _automation_meta(raw: Dict[str, Any]) -> Dict[str, Any]:
    meta = raw.get("automation")
    if not isinstance(meta, dict):
        meta = {}
        raw["automation"] = meta
    return meta


def note_manual_alarm_action(action: str, *, at: Optional[datetime] = None) -> None:
    """Record a manual alarm command so automation does not immediately undo it."""

    raw = _load_state()
    meta = _automation_meta(raw)
    meta["manual_alarm_action"] = action
    meta["manual_alarm_action_at"] = _iso(at or now_utc())
    _save_state(raw)


def set_kids_home_override(active: bool, *, at: Optional[datetime] = None) -> None:
    """Persist the transient 'kids home' override (arm perimeter, not full).

    Lives in the runtime ``automation`` meta — not the persisted config knobs —
    because it is auto-reset on the next disarm-on-arrival.
    """

    raw = _load_state()
    meta = _automation_meta(raw)
    meta["kids_home_override"] = bool(active)
    meta["kids_home_override_at"] = _iso(at or now_utc())
    _save_state(raw)


def load_kids_home_override() -> bool:
    """Return the transient 'kids home' override flag (defaults off)."""

    meta = _load_state().get("automation", {})
    if not isinstance(meta, dict):
        return False
    return bool(meta.get("kids_home_override", False))


def _mark_key(kind: str, key: str, outcome: str) -> None:
    """The single writer for the ``last_<kind>_*`` edge-trigger bookkeeping."""

    raw = _load_state()
    meta = _automation_meta(raw)
    meta[f"last_{kind}_key"] = key
    meta[f"last_{kind}_outcome"] = outcome
    meta[f"last_{kind}_at"] = _iso(now_utc())
    _save_state(raw)


def mark_decision_applied(decision: PresenceDecision, outcome: str) -> None:
    """Remember an applied decision key to keep actions edge-triggered."""

    _mark_key(decision.kind, decision.key, outcome)


def mark_disarm_satisfied(key: str) -> None:
    """Consume a disarm key that an already-disarmed panel made moot.

    Recording it here is what stops it from sitting pending until the panel is
    next armed — see :func:`satisfied_disarm_key`.
    """

    _mark_key("disarm", key, "already disarmed")


def _last_key(kind: str) -> str:
    meta = _load_state().get("automation", {})
    return str(meta.get(f"last_{kind}_key") or "") if isinstance(meta, dict) else ""


def _manual_after(transition_at: datetime) -> bool:
    meta = _load_state().get("automation", {})
    if not isinstance(meta, dict):
        return False
    manual_at = _parse_dt(meta.get("manual_alarm_action_at"))
    return manual_at is not None and manual_at >= transition_at


def _older_than(transition_at: datetime, stamp: datetime, max_age_s: int) -> bool:
    """True when ``transition_at`` predates ``stamp`` by more than ``max_age_s``.

    ``max_age_s <= 0`` means unbounded — the explicit opt-out.
    """

    if max_age_s <= 0:
        return False
    return (stamp - transition_at).total_seconds() > max_age_s


def missing_people(
    people: Iterable[PersonPresence], known_person_ids: Iterable[str]
) -> tuple[str, ...]:
    """Roster members with no record at all in the current presence state.

    The decision gates below can only reason about people they can *see*: a
    person whose record has vanished outright looks exactly like a household
    that never had them. Comparing against the roster is what turns that
    silence back into a fact — and every caller below treats a non-empty
    result by refusing to act.
    """

    present = {p.person_id for p in people}
    known = {str(pid).strip() for pid in known_person_ids if str(pid).strip()}
    return tuple(sorted(known - present))


def _accounted_for(
    people: Iterable[PersonPresence],
    known_person_ids: Iterable[str],
) -> Optional[list[PersonPresence]]:
    """The alarm-safety input gate: a non-empty roster with no member missing.

    ``None`` means refuse to act. A shrunken roster is not a smaller household, so
    this refuses both directions (refusing a disarm leaves the house armed, the
    safe way to be wrong). One copy keeps the decision, the satisfied-disarm key
    and the arm-block diagnosis agreeing on what "everyone is accounted for" means.
    """

    current = list(people)
    if not current or missing_people(current, known_person_ids):
        return None
    return current


def evaluate_alarm_decision(
    people: Iterable[PersonPresence],
    *,
    security_mode: str,
    config: PresenceAutomationConfig,
    at: Optional[datetime] = None,
    override_perimeter: bool = False,
    known_person_ids: Iterable[str] = (),
    guardian_home_name: Optional[str] = None,
    guardian_unread: bool = False,
    skip_away_arm: bool = False,
) -> Optional[PresenceDecision]:
    """Return the next alarm action, or ``None`` when no action is safe.

    ``override_perimeter`` (the "kids home" toggle) arms perimeter instead of
    full on the everyone-away trigger; the disarm path is unaffected.
    Each person's last Shortcut report decides, whatever its age.
    ``known_person_ids`` is the roster this household is supposed
    to be tracking; a member with no record at all refuses every decision.
    ``guardian_home_name`` is the display name of an untracked
    household member (e.g. "Nonna") whose iCloud/Find My read currently shows
    them home and fresh (<24h by default) — set by the caller, which owns the
    staleness/matching logic since it isn't webhook-tracked "presence" at all.
    When set, the everyone-away arm trigger below returns a ``guardian_hold``
    decision instead of arming: takes priority over ``override_perimeter``,
    since a person actually home means no mode should engage. Deliberately
    keyed and edge-triggered independently of the ordinary ``arm`` key (see
    the branch below) so the underlying "everyone away" arm trigger is left
    unconsumed — once the guardian leaves or their read goes stale, the same
    departure episode can still arm normally.

    ``guardian_unread`` says a configured guardian's read is not established,
    which is not the same as away: the arm about to be issued becomes a
    ``guardian_unread`` decision, returned on every call until the caller
    records it (once the owner has been told). It leaves the ``arm`` key
    unconsumed too, so a read that arrives later still holds or arms.

    ``skip_away_arm`` (the one-shot "Don't arm when away" toggle) turns the
    arm that is about to be issued into a ``skip_arm`` decision carrying the
    same ``arm:`` key. It never creates an arm and loses to the guardian hold.
    """

    stamp = at or now_utc()
    if not config.auto_arm_enabled and not config.auto_disarm_enabled:
        return None

    current = _accounted_for(people, known_person_ids)
    if current is None:
        return None

    home = [p for p in current if p.state == "home"]
    away = [p for p in current if p.state == "away"]

    if home and config.auto_disarm_enabled and security_mode != "disarmed":
        return _disarm_decision(home, config=config, stamp=stamp)

    if len(away) == len(current) and config.auto_arm_enabled and security_mode == "disarmed":
        return _arm_decision(
            away,
            config=config,
            stamp=stamp,
            override_perimeter=override_perimeter,
            guardian_home_name=guardian_home_name,
            guardian_unread=guardian_unread,
            skip_away_arm=skip_away_arm,
        )
    return None


def _disarm_decision(
    home: list[PersonPresence],
    *,
    config: PresenceAutomationConfig,
    stamp: datetime,
) -> Optional[PresenceDecision]:
    """The disarm branch of :func:`evaluate_alarm_decision`: someone is home
    and the panel is armed."""

    # Transition time, not last-seen — so a deliberate (scheduled/manual) arm
    # while people are already home isn't undone, and the key stays stable
    # across pings. A genuine away→home arrival advances state_since and lets
    # the disarm fire once, as intended.
    transition_at = max(p.state_since for p in home)
    key = f"disarm:{transition_at.isoformat()}"
    if key == _last_key("disarm") or _manual_after(transition_at):
        return None
    # Freshness bound. An arrival the engine never got to act on -
    # because the panel was already disarmed when it landed - stays pending
    # indefinitely and fires the moment the panel is next armed. That is how
    # a 22:43 keypad arm was undone by a 19:51 arrival: nearly three hours
    # later, reported as a "first confirmed arrival". An arrival that old is
    # not news, so refuse it outright.
    #
    # Deliberately NOT applied to the arm path below, and it must stay that
    # way: refusing a stale disarm leaves the house armed (fails safe), but
    # refusing a stale arm would leave an empty house unarmed after any
    # webapp downtime longer than the bound (fails unsafe). The two
    # directions are asymmetric on purpose - do not "symmetrise" this.
    if _older_than(transition_at, stamp, config.disarm_max_age_s):
        return None
    return PresenceDecision(
        kind="disarm",
        action=config.disarm_action,
        key=key,
        reason="first confirmed arrival",
        transition_at=transition_at,
    )


def _arm_decision(
    away: list[PersonPresence],
    *,
    config: PresenceAutomationConfig,
    stamp: datetime,
    override_perimeter: bool,
    guardian_home_name: Optional[str],
    guardian_unread: bool = False,
    skip_away_arm: bool = False,
) -> Optional[PresenceDecision]:
    """The arm branch of :func:`evaluate_alarm_decision`: every tracked person
    is away and the panel is disarmed."""

    # When everyone left (transition time), not last-seen — so the arm-away
    # grace counts from the actual departure and same-state pings can't keep
    # resetting it.
    all_away_since = max(p.state_since for p in away)
    if (stamp - all_away_since).total_seconds() < config.arm_away_after_s:
        return None
    if guardian_home_name:
        # Own key namespace ("guardian_hold", not "arm") so recording this
        # decision never marks the real arm key as applied - the everyone-
        # away trigger must still be able to fire later for this same
        # episode once the guardian leaves or their read goes stale.
        hold_key = f"guardian_hold:{guardian_home_name}:{all_away_since.isoformat()}"
        if hold_key == _last_key("guardian_hold") or _manual_after(all_away_since):
            return None
        return PresenceDecision(
            kind="guardian_hold",
            action="hold",
            key=hold_key,
            reason=f"everyone tracked away, but {guardian_home_name} is home",
            transition_at=all_away_since,
        )
    key = f"arm:{all_away_since.isoformat()}"
    if key != _last_key("arm") and not _manual_after(all_away_since):
        if guardian_unread:
            unread_key = f"guardian_unread:{all_away_since.isoformat()}"
            if unread_key == _last_key("guardian_unread"):
                return None
            return PresenceDecision(
                kind="guardian_unread",
                action="wait",
                key=unread_key,
                reason="everyone tracked away, but guardian presence is not established",
                transition_at=all_away_since,
            )
        if skip_away_arm:
            # Last, after every gate above: the skip only replaces an arm that
            # was about to be sent, and shares its key so recording it consumes
            # this departure's arm.
            return PresenceDecision(
                kind="skip_arm",
                action="skip",
                key=key,
                reason="everyone away past grace (Don't arm when away)",
                transition_at=all_away_since,
            )
        return PresenceDecision(
            kind="arm",
            action="perimeter" if override_perimeter else config.arm_action,
            key=key,
            reason=(
                "everyone away past grace (kids-home override)"
                if override_perimeter
                else "everyone away past grace"
            ),
            transition_at=all_away_since,
        )
    return None


def satisfied_disarm_key(
    people: Iterable[PersonPresence],
    *,
    security_mode: str,
    config: PresenceAutomationConfig,
    at: Optional[datetime] = None,
    known_person_ids: Iterable[str] = (),
) -> Optional[str]:
    """The disarm key an already-disarmed panel has made moot.

    :func:`evaluate_alarm_decision` only records a disarm key when it *acts* on
    it. An arrival that lands while the panel is already disarmed therefore
    produces a key that is never recorded — there is nothing to do — and it
    stays pending until the panel is next armed, at which point it fires and
    undoes that arm. The observed case: two people arriving 32 s apart, the
    second arrival left pending for nearly three hours.

    Returning the key here lets the consumer record it as satisfied at the
    moment it becomes moot, which is the honest bookkeeping: the condition
    "someone is home and the panel should be disarmed" *is* met, just not by us.

    Applies the decision path's *input* gates (enabled, roster) so it can
    only ever consume a key that path would itself have considered. It
    deliberately does not check ``_manual_after``: that timestamp only moves
    forward, so consuming can never do anything but prevent a deliberate arm
    from being undone. ``None`` when there is nothing to consume.
    """

    if not config.auto_disarm_enabled or security_mode != "disarmed":
        return None
    current = _accounted_for(people, known_person_ids)
    if current is None:
        return None
    home = [p for p in current if p.state == "home"]
    if not home:
        return None
    key = f"disarm:{max(p.state_since for p in home).isoformat()}"
    return None if key == _last_key("disarm") else key


def evaluate_arm_block(
    people: Iterable[PersonPresence],
    *,
    security_mode: str,
    config: PresenceAutomationConfig,
    known_person_ids: Iterable[str] = (),
) -> Optional[PresenceBlock]:
    """Name who is keeping an otherwise-armable house from auto-arming.

    Fires only on the shape "someone left, but the panel is still disarmed
    because at least one other tracked person is still home". It feeds the
    Presence automation note in Settings; it never pages anyone, since a
    partly-occupied house is the normal state.
    """

    if not config.auto_arm_enabled or security_mode != "disarmed":
        return None
    # A missing roster member is :func:`evaluate_missing_block`'s story to
    # tell, not this one's — naming the person still home while the engine has
    # lost sight of someone else entirely would name the wrong blocker.
    current = _accounted_for(people, known_person_ids)
    if current is None:
        return None
    home = [p for p in current if p.state == "home"]
    away = [p for p in current if p.state == "away"]
    if not home or not away:
        return None
    since = min(p.state_since for p in home)
    blocking_ids = tuple(sorted(p.person_id for p in home))
    key = f"block:{','.join(blocking_ids)}:{since.isoformat()}"
    return PresenceBlock(key=key, blocking_person_ids=blocking_ids, since=since)


@dataclass(frozen=True)
class MissingPresenceBlock:
    """Diagnostic: roster members with no presence record at all.

    The engine doesn't know they exist any more, and every decision refuses to
    act until they report again — the alternative is a vanished person being
    invisible to every gate, which is how the house could arm itself on a
    household of two with one person asleep inside.
    """

    key: str
    missing_person_ids: tuple[str, ...]


def evaluate_missing_block(
    people: Iterable[PersonPresence],
    *,
    config: PresenceAutomationConfig,
    known_person_ids: Iterable[str] = (),
) -> Optional[MissingPresenceBlock]:
    """Diagnose whether a roster member with no record is blocking automation."""

    if not config.auto_arm_enabled and not config.auto_disarm_enabled:
        return None
    # Deliberately no "nothing to say when there are no people" early return:
    # an empty state file with a non-empty roster is the *loudest* case there
    # is — the whole household's records are gone — and it must reach Telegram
    # rather than be filed as "nobody is configured".
    missing_ids = missing_people(list(people), known_person_ids)
    if not missing_ids:
        return None
    return MissingPresenceBlock(
        key=f"missing:{','.join(missing_ids)}", missing_person_ids=missing_ids
    )


def append_trigger_log(event: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Append one audit event to the gitignored presence-trigger JSONL log.

    Delegates to the shared :mod:`src.activity_log` writer so there is a single
    append-only JSONL implementation across the app; the presence trigger log
    keeps its own filename and fields.
    """

    from src.activity_log import append_activity

    target = Path(path) if path is not None else TRIGGER_LOG_PATH
    append_activity("presence", event, path=target)

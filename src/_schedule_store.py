"""Shared read/clean helpers for weekly schedule-entry JSON stores.

This module owns the mechanics every schedule and prefs store shares: the
JSON read/save pair (:func:`read_json` / :func:`save_json`), the
list-of-entries load/save pair (:func:`load_entry_list` /
:func:`save_entry_list`), the id/time/date/days field cleaners
(:func:`safe_id`, :func:`clean_time`, :func:`clean_date`, :func:`clean_days`),
the shared schedule entry (:class:`ScheduleCore`, :func:`clean_core`) with its
due check (:func:`due_occurrence`), next and last run (:func:`next_fire`,
:func:`last_fire`) and save rule for a late one-off (:func:`switch_off_late_one_offs`), and the
persisted once-a-day fire latch (:class:`DailyFireLatch`, configured by a
:class:`FireLatchPolicy`) the schedule engines fire through, and their tick
(:func:`run_due_entries`). A feature's entry
extends :class:`ScheduleCore` with its own action fields only.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Sequence,
    TypeVar,
)

from src import activity_log
from src._atomic_json import write_json_atomic
from src.local_time import HOME_TZ, to_home_wall

logger = logging.getLogger(__name__)

T = TypeVar("T")

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DAY_SET = frozenset(DAYS)
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# A store that exists but momentarily can't be opened is nearly always another
# process's `os.replace` window — on Windows that surfaces as a sharing
# violation (`PermissionError`/`[Errno 13]`) lasting milliseconds. Retry a few
# times before concluding anything; the total stall is bounded well under a
# second so it's safe on the webapp's event loop, where every background tick
# reads these stores.
_READ_ATTEMPTS = 4
_READ_RETRY_DELAY_S = 0.05


class StoreUnreadableError(RuntimeError):
    """A store file exists but its contents could not be established.

    Deliberately *not* interchangeable with "the file isn't there".
    Every :func:`read_json` caller in this repo is a read-modify-save
    store, so handing back an empty default on a failed read means the next
    save persists that phantom empty over the real data. That is exactly how a
    transient sharing violation on ``config/presence_state.json`` erased the
    presence roster and let auto-arm fire "everyone away" on a household of
    two with one person asleep inside.

    Raising instead keeps the failure in its own state — unknown, not empty —
    so a background loop logs a failed tick and simply doesn't act, and nothing
    is written on top of data nobody could read.
    """


def read_json(path: Path, default: Any) -> Any:
    """Return parsed JSON from ``path``, or ``default`` if the file is absent.

    Raises :class:`StoreUnreadableError` when the file *exists* but cannot be
    read or parsed after :data:`_READ_ATTEMPTS` tries — an absent store and an
    unreadable one are different facts and must not share a return value.
    """

    last_exc: Exception | None = None
    for attempt in range(_READ_ATTEMPTS):
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            last_exc = exc
        if attempt + 1 < _READ_ATTEMPTS:
            time.sleep(_READ_RETRY_DELAY_S)
    # Re-check rather than assume: a store legitimately deleted mid-retry is
    # absent, not unreadable, and still deserves the default.
    if not path.exists():
        return default
    logger.error(
        "❌ Could not read %s after %d attempts (%s) — refusing to treat it as empty",
        path,
        _READ_ATTEMPTS,
        last_exc,
    )
    raise StoreUnreadableError(f"could not read {path}: {last_exc}") from last_exc


def save_json(path: Path, data: Any) -> None:
    """Atomically persist ``data`` to ``path`` and log the standard save message."""

    write_json_atomic(path, data)
    logger.info("💾 Saved %s", path)


def clean_entry_list(
    raw: Any, clean: Callable[[dict, str], Optional[T]], id_prefix: str
) -> List[T]:
    """Run ``clean`` over every dict in ``raw``; anything else is dropped.

    ``clean`` gets the item and a ``f"{id_prefix}-{n}"`` fallback id (``n``
    counts from 1 over *all* items, so a skipped non-dict still consumes a
    number). A cleaner may return ``None`` to reject an item. A non-list
    ``raw`` yields ``[]``.
    """

    if not isinstance(raw, list):
        return []
    out: List[T] = []
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        entry = clean(item, f"{id_prefix}-{idx}")
        if entry is not None:
            out.append(entry)
    return out


def load_entry_list(
    path: Path,
    clean: Callable[[dict, str], Optional[T]],
    id_prefix: str,
    *,
    warn_not_list: bool = True,
) -> List[T]:
    """Return the cleaned entry list persisted at ``path``, or ``[]`` if absent.

    A file holding something other than a JSON list also reads as ``[]``
    (logged unless ``warn_not_list`` is ``False``). An unreadable file still
    raises :class:`StoreUnreadableError` — see :func:`read_json`.
    """

    raw = read_json(path, [])
    if warn_not_list and not isinstance(raw, list):
        logger.warning("⚠️ %s is not a JSON list; returning empty", path)
    return clean_entry_list(raw, clean, id_prefix)


def save_entry_list(path: Path, entries: Sequence[Any]) -> None:
    """Atomically persist dataclass ``entries`` as a JSON list."""

    save_json(path, [asdict(entry) for entry in entries])


def safe_id(value: Any, fallback: str) -> str:
    """Sanitize an untrusted id into a DOM/key-safe slug, or ``fallback``."""

    raw = str(value or fallback).strip()
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
    return safe or fallback


def clean_time(value: Any, default: str) -> str:
    """Coerce an untrusted value into a valid ``HH:MM`` string, or ``default``."""

    raw = str(value or default).strip()
    if not _TIME_RE.match(raw):
        return default
    hour, minute = (int(part) for part in raw.split(":", 1))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{hour:02d}:{minute:02d}"
    return default


def clean_date(value: Any) -> Optional[str]:
    """Coerce an untrusted value into a valid ``YYYY-MM-DD`` string, or ``None``."""

    raw = str(value or "").strip()
    if not raw or not _DATE_RE.match(raw):
        return None
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        return None
    return raw


def clean_days(value: Any) -> List[str]:
    """Coerce an untrusted value into a de-duplicated list of valid day codes."""

    if not isinstance(value, list):
        return list(DAYS)
    seen: List[str] = []
    for item in value:
        day = str(item).strip().lower()[:3]
        if day in _DAY_SET and day not in seen:
            seen.append(day)
    return seen or list(DAYS)


@dataclass(frozen=True)
class ScheduleCore:
    """What every schedule entry shares: when it runs, and whether it is on.

    ``date`` (``YYYY-MM-DD``) makes the entry a one-off: it runs on that local
    date only and ``days`` is ignored. Otherwise it runs on ``days`` (empty or
    ``None`` = every day).
    """

    id: str
    enabled: bool = True
    time: str = "08:00"
    days: Optional[List[str]] = None
    date: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "days", list(self.days) if self.days else list(DAYS))


E = TypeVar("E", bound=ScheduleCore)


def clean_core(raw: Dict[str, Any], fallback_id: str, default_time: str) -> Dict[str, Any]:
    """The cleaned :class:`ScheduleCore` fields of an untrusted entry, as kwargs.

    A stored entry with no ``date`` reads as a recurring one.
    """

    return {
        "id": safe_id(raw.get("id"), fallback_id),
        "enabled": raw.get("enabled") is not False,
        "time": clean_time(raw.get("time"), default_time),
        "days": clean_days(raw.get("days")),
        "date": clean_date(raw.get("date")),
    }


def runs_on(entry: ScheduleCore, day: date) -> bool:
    """Whether ``entry`` has a run on the local date ``day``."""

    if entry.date:
        return entry.date == day.isoformat()
    return DAYS[day.weekday()] in (entry.days or DAYS)


def _run_instant(entry: ScheduleCore, day: date) -> datetime:
    """The UTC instant of ``entry``'s run on ``day``.

    A wall time the spring change skips runs at the first instant that exists
    after it; one the autumn change repeats runs at its first occurrence.
    """

    hour, minute = (int(part) for part in entry.time.split(":", 1))
    wall = datetime(day.year, day.month, day.day, hour, minute)
    while True:
        instant = wall.replace(tzinfo=HOME_TZ).astimezone(timezone.utc)
        if instant.astimezone(HOME_TZ).replace(tzinfo=None) == wall:
            return instant
        wall += timedelta(minutes=1)


def due_occurrence(
    entry: ScheduleCore, now: datetime, policy: FireLatchPolicy, grace_s: int
) -> Optional[str]:
    """The local date (``YYYY-MM-DD``) of ``entry``'s run that is due, or ``None``.

    ``policy.window`` says how long a run stays due: ``"grace"`` for
    ``grace_s`` seconds (never past local midnight), ``"rest_of_day"`` until
    local midnight. With ``policy.look_back`` a run late yesterday also stays
    due past midnight, up to ``grace_s`` seconds after its time. The latch is
    marked with the returned date, so a run caught after midnight never spends
    the next day's. Elapsed time is measured in UTC: same-zone subtraction is
    wall-clock arithmetic and is an hour off across a DST change.
    """

    local = to_home_wall(now)
    today = local.date()
    candidates = [today]
    if policy.look_back:
        candidates.append(today - timedelta(days=1))
    for day in candidates:
        if not runs_on(entry, day):
            continue
        elapsed = (local.astimezone(timezone.utc) - _run_instant(entry, day)).total_seconds()
        if elapsed < 0:
            continue
        if elapsed < grace_s or (policy.window == "rest_of_day" and day == today):
            return day.isoformat()
    return None


def next_fire(entry: ScheduleCore, now: datetime) -> Optional[datetime]:
    """``entry``'s next run as an aware home-zone datetime.

    ``None`` when it has none: disabled, or a one-off whose run has passed.
    """

    if not entry.enabled:
        return None
    local = to_home_wall(now)
    if entry.date:
        days = [date.fromisoformat(entry.date)]
    else:
        # Today's run may have passed, so the same weekday a week on counts too.
        days = [local.date() + timedelta(days=offset) for offset in range(8)]
    for day in days:
        if not runs_on(entry, day):
            continue
        instant = _run_instant(entry, day)
        if instant >= local.astimezone(timezone.utc):
            return instant.astimezone(HOME_TZ)
    return None


def last_fire(entry: ScheduleCore, now: datetime) -> Optional[datetime]:
    """``entry``'s most recent run up to ``now`` as an aware home-zone datetime.

    ``None`` when it is disabled or has not run yet.
    """

    if not entry.enabled:
        return None
    local = to_home_wall(now)
    if entry.date:
        days = [date.fromisoformat(entry.date)]
    else:
        # Today's run may be still to come, so the same weekday a week ago counts.
        days = [local.date() - timedelta(days=offset) for offset in range(8)]
    for day in days:
        if not runs_on(entry, day):
            continue
        instant = _run_instant(entry, day)
        if instant <= local.astimezone(timezone.utc):
            return instant.astimezone(HOME_TZ)
    return None


def home_now() -> datetime:
    """The clock a save is judged against."""

    return datetime.now(HOME_TZ)


def switch_off_late_one_offs(
    entries: Sequence[E], stored: Sequence[ScheduleCore]
) -> List[E]:
    """``entries`` as they should be saved over ``stored``: late one-offs off.

    A one-off is late when this save arms it (new, switched on, or moved to
    another date or time) after its run instant; switched off, it never fires.
    One stored enabled with the same date and time stays on: it is a run the
    app has still to catch up with, not one asked for in the past.
    """

    armed = {(entry.id, entry.date, entry.time) for entry in stored if entry.enabled}
    now = home_now()
    saved: List[E] = []
    for entry in entries:
        if (
            entry.enabled
            and entry.date
            and (entry.id, entry.date, entry.time) not in armed
            and next_fire(entry, now) is None
        ):
            logger.info(
                "ℹ️ One-off %s saved after its time (%s %s): switched off",
                entry.id, entry.date, entry.time,
            )
            entry = replace(entry, enabled=False)
        saved.append(entry)
    return saved


def spend_one_off(entries: Sequence[E], fired: ScheduleCore) -> Optional[List[E]]:
    """``entries`` with the one-off ``fired`` switched off, or ``None`` if unchanged.

    Pass a list read after the fire: an entry the owner edited meanwhile no
    longer equals ``fired`` and is left alone, as is a recurring one.
    """

    if not fired.date or fired not in entries:
        return None
    return [replace(entry, enabled=False) if entry == fired else entry for entry in entries]


FIRE_SKIPPED = "skipped"
"""What a fire callable returns when it deliberately did not act (a presence
rule not met, say), so its engine's policy decides whether the day is spent."""


@dataclass(frozen=True)
class FireLatchPolicy:
    """How one schedule engine spends an entry's once-a-day fire.

    ``window`` names the engine's due window, ``"grace"`` (a few minutes past
    HH:MM) or ``"rest_of_day"`` (until midnight, so a failure keeps retrying);
    the engine's due function enforces it. ``look_back`` keeps a run late
    yesterday due past midnight (:func:`due_occurrence`). ``mark_before_fire``
    spends the day before the fire is attempted, so a failure is not retried; otherwise
    only a fire that returns normally spends it. ``skip_consumes_day`` decides
    whether a fire that returns :data:`FIRE_SKIPPED` spends the day too.
    """

    name: str
    file_name: str
    window: Literal["grace", "rest_of_day"]
    mark_before_fire: bool = False
    skip_consumes_day: bool = False
    look_back: bool = False


FireDayState = Literal["unfired", "fired"]
"""One entry's once-a-day fire on one local date: ``fired`` once that date is
spent, ``unfired`` for any other date or a key never spent. The only mapping
from the persisted key -> day facts to a state is :func:`derive_fire_day_state`."""


def derive_fire_day_state(spent_day: Optional[str], day: str) -> FireDayState:
    """``fired`` when the entry's last spent date is ``day``, else ``unfired``."""
    return "fired" if spent_day == day else "unfired"


class DailyFireLatch:
    """Entry key -> the local date it last fired, persisted under ``logs/``.

    Persisted so a tray restart that lands inside an entry's due window does
    not fire it a second time that day. The file is a flat
    ``{key: "YYYY-MM-DD"}`` object; a missing or unreadable file starts empty.
    """

    def __init__(self, policy: FireLatchPolicy) -> None:
        self.policy = policy
        self._days: Dict[str, str] = self._load()
        # Key -> the day its window was seen open without a fire yet, so a
        # window that closes unfired is logged exactly once.
        self._open: Dict[str, str] = {}

    @property
    def path(self) -> Path:
        # Read at call time so a redirected logs directory (tests) is honoured.
        return activity_log.LOGS_DIR / self.policy.file_name

    @property
    def days(self) -> Dict[str, str]:
        """A copy of the persisted key -> day map."""
        return dict(self._days)

    def _load(self) -> Dict[str, str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("⚠️ %s fire state unreadable, starting empty: %s", self.policy.name, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): v for k, v in raw.items() if isinstance(v, str)}

    def _save(self) -> None:
        try:
            write_json_atomic(self.path, self._days, indent=None)
        except OSError as exc:
            logger.warning("⚠️ Could not persist %s fire state: %s", self.policy.name, exc)

    def fired(self, key: str, day: str) -> bool:
        """True when ``key`` already fired on ``day``."""
        return derive_fire_day_state(self._days.get(key), day) == "fired"

    def mark(self, key: str, day: str) -> None:
        """Spend ``day`` for ``key`` and persist. Keys last spent before the
        previous day are dropped: a run caught just after midnight belongs to
        yesterday, so yesterday and today are the dates ever compared."""
        oldest = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
        self._days = {k: v for k, v in self._days.items() if v >= oldest}
        self._days[key] = day
        self._save()

    def replace(self, days: Dict[str, str]) -> None:
        """Start over with only ``days`` spent, for entries that were all replaced.

        An entry of the new set can share its id with one that already ran
        today; without this it would skip its own run.
        """
        self._days = dict(days)
        self._open = {}
        self._save()

    def note_window(self, key: str, day: str, due: bool) -> None:
        """Track ``key``'s due window; log once when it closes unfired."""
        if due:
            if self.fired(key, day):
                self._open.pop(key, None)
            else:
                self._open.setdefault(key, day)
            return
        opened = self._open.pop(key, None)
        if opened is not None and not self.fired(key, opened):
            logger.info(
                "ℹ️ %s %s missed on %s: its %s window closed with no fire",
                self.policy.name, key, opened, self.policy.window,
            )

    async def fire_once(
        self, key: str, day: str, fire: Callable[[], Awaitable[Optional[str]]]
    ) -> bool:
        """Run ``fire`` and spend the day as the policy says.

        Returns ``True`` when ``fire`` acted, ``False`` when it returned
        :data:`FIRE_SKIPPED`. An exception from ``fire`` propagates, after the
        day is spent when the policy marks before firing.
        """
        if self.policy.mark_before_fire:
            self.mark(key, day)
        skipped = await fire() == FIRE_SKIPPED
        if not self.policy.mark_before_fire and (not skipped or self.policy.skip_consumes_day):
            self.mark(key, day)
        return not skipped


async def run_due_entries(
    entries: Sequence[E],
    now: datetime,
    latch: DailyFireLatch,
    grace_s: int,
    *,
    fire: Callable[[E], Awaitable[Optional[str]]],
    spend: Callable[[E], None],
    key: Callable[[E], str] = lambda entry: entry.id,
) -> List[E]:
    """One engine tick: ``fire`` every enabled entry that is due, once per run.

    Returns the entries whose fire acted. ``key`` names an entry in the latch.
    ``latch.policy`` decides how long a run is due and what spends it.
    ``spend`` switches a one-off off once its run is spent; it is asked again
    on later polls inside the window, so a failed save is retried. Nothing
    raises: one entry's failure never stops the others.
    """

    local = to_home_wall(now)
    acted: List[E] = []
    for entry in entries:
        if not entry.enabled:
            continue
        name = key(entry)
        run_day = due_occurrence(entry, local, latch.policy, grace_s)
        latch.note_window(name, run_day or local.date().isoformat(), run_day is not None)
        if run_day is None:
            continue
        if not latch.fired(name, run_day):
            try:
                if await latch.fire_once(name, run_day, lambda e=entry: fire(e)):
                    acted.append(entry)
            except Exception as exc:  # noqa: BLE001 — never kill the loop
                logger.warning("⚠️ %s apply failed for %s: %s", latch.policy.name, name, exc)
                # A policy that marks first has spent the run all the same.
                if not latch.fired(name, run_day):
                    continue
        if not entry.date:
            continue
        try:
            spend(entry)
        except Exception as exc:  # noqa: BLE001 — never kill the loop
            logger.warning(
                "⚠️ Could not switch off one-off %s %s: %s", latch.policy.name, name, exc
            )
    return acted

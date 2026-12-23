"""One RISCO event-log scanner for the alarm engines.

``alarm_scene_automation`` and ``security_override_automation``
both act on RISCO's event log rather than its live alarm flags: diff
``fetch_events()`` against a disk-persisted cursor, re-check that cursor
immediately before claiming each new event so two concurrent scans (an
orphaned process after a tray restart) can't both act on one, throttle
how often the log is read and never let two scans overlap in one process.
This module holds that workflow once; each engine supplies its cursor store,
which events it wants and what to do with each.

The engines differ in one way, kept as ``claim_before_handle``:

* ``True`` (alarm scene): the claim is saved *before* the handler runs, which
  shrinks the cross-process race window to a couple of file reads. A handler
  that fails is never retried; its event is already claimed.
* ``False`` (alarm override): the handler runs first and the claim is saved
  after, because the handler itself rewrites the store the cursor lives in. A
  handler that raises leaves the cursor where it was, so the next scan
  retries that event.

**One fetch for every reader.** Both engines and ``/api/security/events`` read
through :data:`EVENTS_SNAPSHOT`, because each fetch is a full cloud login. A
scan accepts only a fetch that began at or after the scan came due, so sharing
never hands an engine an older log than a fetch of its own would. The page
accepts one up to the snapshot's ``max_age_s`` old.

The scanner logs through the engine's own logger and never catches a handler
failure itself: the override engine wraps its whole scan, the scene engine's
onset handler isolates its own failures.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, List, Optional

from app.webapp.read_snapshot import ReadSnapshot
from src.security.risco_client import RiscoCommandError, SecurityEvent, fetch_events

# pyrisco's event-log ``type`` for a genuine "system has gone off" alarm entry
# (as opposed to e.g. "zone bypassed" / "zone omitted"). Confirmed live against
# production RISCO events.
ALARM_EVENT_TYPE = "triggered"

# Entries per shared fetch: what each engine scans and what the page asks for.
EVENTS_COUNT = 50

# Readers of the shared log queue behind a fetch in flight, so a hung one must
# end by itself. Above the slowest successful read in the slow-request log (21 s).
FETCH_TIMEOUT_S = 30.0

EventsFetch = Callable[[], Awaitable[List[SecurityEvent]]]


async def _bounded(fetch: EventsFetch) -> List[SecurityEvent]:
    """``fetch``, given up on after :data:`FETCH_TIMEOUT_S`."""
    try:
        return await asyncio.wait_for(fetch(), FETCH_TIMEOUT_S)
    except asyncio.TimeoutError as exc:
        raise RiscoCommandError(
            f"RISCO Cloud did not return the event log within {FETCH_TIMEOUT_S:.0f} s."
        ) from exc


# No tick of its own: the alarm-override scan renews it every 20 s, and
# ``max_age_s`` sits above that spacing so a page read finds it in memory. With
# no scan running, a page read past the bound fetches inline.
EVENTS_SNAPSHOT: ReadSnapshot[List[SecurityEvent]] = ReadSnapshot(
    "security_events",
    lambda: _bounded(lambda: fetch_events(count=EVENTS_COUNT)),  # looked up per call, for tests
    max_age_s=30.0,
    tick_s=30.0,
    demand_window_s=0,
)


class EventLogScanner:
    """Throttle, overlap guard and cursor claim for one event-log consumer.

    Holds process-lifetime cadence state only; scan progress lives in the
    engine's on-disk cursor, so a restart resumes where it left off.
    """

    def __init__(self, *, logger: logging.Logger, read_fail_msg: str, claim_before_handle: bool) -> None:
        self._logger = logger
        self._read_fail_msg = read_fail_msg
        self._claim_before_handle = claim_before_handle
        self.last_scan: Optional[float] = None
        self.running = False

    def due(self, interval_s: float, *, now: Optional[float] = None, join: bool = False) -> bool:
        """True (and the window restarts) when ``interval_s`` has passed since the last due scan.

        ``join`` makes it due now: the other engine's scan starts this tick, so
        going along costs no login and keeps the two in step from then on.
        """

        instant = time.monotonic() if now is None else now
        if not join and self.last_scan is not None and (instant - self.last_scan) < interval_s:
            return False
        self.last_scan = instant
        return True

    async def guarded(self, body: Callable[[], Awaitable[None]]) -> None:
        """Run ``body`` unless a scan is already in flight in this process.

        A slow handler (capture + vision) can outlast one throttle window.
        """

        if self.running:
            return
        self.running = True
        try:
            await body()
        finally:
            self.running = False

    async def scan(
        self,
        *,
        fetch: EventsFetch,
        wanted: Callable[[Any], bool],
        load_cursor: Callable[[], Optional[str]],
        save_cursor: Callable[[str], None],
        handle: Callable[[Any], Awaitable[None]],
    ) -> None:
        """Hand every wanted event newer than the cursor to ``handle``, oldest first."""

        since = time.monotonic() if self.last_scan is None else self.last_scan
        try:
            events = await EVENTS_SNAPSHOT.read_since(since, lambda: _bounded(fetch))
        except Exception as exc:  # noqa: BLE001 — a detached task must never crash silently
            self._logger.warning(self._read_fail_msg, exc)
            return

        relevant = sorted((e for e in events if wanted(e)), key=lambda e: e.time)
        if not relevant:
            return

        cursor = load_cursor()
        if cursor is None:
            # First run ever: establish the baseline without replaying
            # fetch_events()'s full history window as new events.
            save_cursor(relevant[-1].time)
            return

        for event in [e for e in relevant if e.time > cursor]:
            # Re-check the persisted cursor right before claiming: a concurrent
            # scan may have read the same stale cursor and already claimed
            # this event. Confirmed live: two deliveries of one
            # alarm a few hundred ms to ~5 s apart.
            latest = load_cursor()
            if latest is not None and latest >= event.time:
                continue
            if self._claim_before_handle:
                save_cursor(event.time)
                await handle(event)
            else:
                await handle(event)
                save_cursor(event.time)

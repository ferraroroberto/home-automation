"""In-memory snapshot of a slow read, served off the request path.

A read that goes to the cloud on every request (MELCloud's ``/api/units``
logs in from scratch each time, ~1.6 s) is answered from memory instead.

**Freshness.** :meth:`ReadSnapshot.tick_forever` (started from the webapp
lifespan) refetches every ``tick_s`` while the endpoint was read within
``demand_window_s``, and idles otherwise, so an unwatched app polls nothing
upstream. A read that finds the snapshot older than ``max_age_s`` (the first
read after an idle spell, or a tick that keeps failing) fetches inline before
answering: old state is never served as current. Every answer carries its age
(:meth:`ReadSnapshot.describe`), stamped from the moment the fetch *started*,
so the age is that of the oldest data in it.

**Serve-stale mode** (``stale_after_s``) is for a read whose upstream is
too slow or too fragile to ever sit in a request (the Modbus dongle: a cold
rediscovery is seconds). Once a value exists a read never fetches inline: it
answers with the last value, honestly aged, and one shared background task
refreshes it. The age alone isn't left to say "upstream is down": past
``stale_after_s`` the answer's snapshot block says ``stale: true``, and
``error`` carries the last failed refresh's message, so "last good reading,
source not refreshing" is its own state. A write's dirty mark still refetches
inline, and so does the very first read (nothing to serve yet).

**No tick** (``demand_window_s=0``) is for a source this app must never
poll on its own (the LAN's access point and router, the CT-clamp meters): the
snapshot only ever refreshes behind a read, so the device sees at most the
reads it saw before the snapshot existed. ``tick_s`` then only spaces retries
of a failing serve-stale refresh.

**Shared fetches.** A loop in this process that polls the same upstream on
its own clock (the HVAC engine logs in to MELCloud every minute) fetches
through :func:`refresh`, so its read also answers the endpoint: a reader
arriving after the demand window lapsed finds data the loop just fetched
instead of logging in again inside the request. A loop that only needs data
no older than the snapshot's ``max_age_s`` (the presence loop's alarm read,
the UPS monitors) reads through :func:`read_fresh` instead, so it fetches only
when nobody else has within that bound. Loops that must not act on anything
older than their own clock tick (the alarm event-log scans) use
:meth:`ReadSnapshot.read_since`: they share a fetch only when it began after
each of them came due.

**Writes.** A write in this process either applies its read-back as a patch
(:meth:`ReadSnapshot.update`) or marks the snapshot dirty
(:meth:`ReadSnapshot.invalidate`) so the next read refetches. Both are
sequence-numbered: a fetch already in flight when a write lands returns data
from before it, so on install the patches newer than the fetch's start are
re-applied on top, and a dirty mark newer than it survives. That prevents a
lost update between overlapping reads and marks.

Every snapshot registers under its name, so a writer outside the endpoint's
router (an automation loop) marks it dirty with :func:`invalidate` without
importing the router, and the lifespan starts every tick from
:func:`registered`.

Everything runs on the webapp's one event loop, so the state needs no thread
lock; the asyncio lock only makes concurrent readers share one fetch.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Generic,
    List,
    Optional,
    Tuple,
    TypeVar,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

_REGISTRY: Dict[str, "ReadSnapshot[Any]"] = {}


def registered() -> List["ReadSnapshot[Any]"]:
    """Every snapshot constructed so far (each wired router declares one)."""
    return list(_REGISTRY.values())


async def refresh(name: str, fetch: Callable[[], Awaitable[T]]) -> T:
    """Fetch with ``fetch`` and install the result in the named snapshot.

    A plain fetch when that snapshot's router isn't loaded.
    """
    snap = _REGISTRY.get(name)
    if snap is None:
        return await fetch()
    return await snap.refresh(fetch)


async def read_fresh(name: str, fetch: Callable[[], Awaitable[T]]) -> T:
    """The named snapshot's value, fetching (with ``fetch``) only when it is
    older than that snapshot's ``max_age_s``.

    For a loop that needs the data on its own clock whether or not anyone
    watches the endpoint: it shares the endpoint's reads instead of adding
    its own. A plain fetch when that snapshot's router isn't loaded.
    """
    snap = _REGISTRY.get(name)
    if snap is None:
        return await fetch()
    return await snap.read_fresh(fetch)


def invalidate(*names: str) -> None:
    """Mark each named snapshot dirty; a no-op for one whose router isn't loaded."""
    for name in names:
        snap = _REGISTRY.get(name)
        if snap is not None:
            snap.invalidate()


class ReadSnapshot(Generic[T]):
    """One slow read, cached with a staleness bound and a demand-gated tick."""

    def __init__(
        self,
        name: str,
        fetch: Callable[[], Awaitable[T]],
        *,
        max_age_s: float,
        tick_s: float,
        demand_window_s: float = 60.0,
        stale_after_s: Optional[float] = None,
    ) -> None:
        self.name = name
        self._fetch = fetch
        self.max_age_s = max_age_s
        self.tick_s = tick_s
        self.demand_window_s = demand_window_s
        self.stale_after_s = stale_after_s
        self._lock = asyncio.Lock()
        self.reset()
        _REGISTRY[name] = self

    def reset(self) -> None:
        """Drop all state (tests, and construction)."""
        self._value: Optional[T] = None
        self._built = 0.0  # monotonic, at fetch start
        self._built_at = ""
        self._seq = 0
        self._patches: List[Tuple[int, Callable[[T], T]]] = []
        self._dirty_seq = 0
        self._last_demand = float("-inf")
        self._attempted = float("-inf")  # monotonic, at the last fetch start, ok or not
        self._error: Optional[str] = None  # last refresh failure; cleared by a success
        self._background: Optional["asyncio.Task[None]"] = None

    def _needs_fetch(self) -> bool:
        return (
            self._value is None
            or self._dirty_seq > 0
            or time.monotonic() - self._built > self.max_age_s
        )

    async def read(self) -> Tuple[T, Dict[str, Any]]:
        """The current value and its age, fetching inline when it is too old.

        A serve-stale snapshot holding a value never fetches inline: it answers
        at once and refreshes in the background. A fetch error otherwise
        propagates to the caller, exactly as an uncached read.
        """
        self._last_demand = time.monotonic()
        if self.stale_after_s is not None and self._value is not None and self._dirty_seq == 0:
            now = time.monotonic()
            # Spaced by tick_s so a failing upstream isn't retried once per request.
            if now - self._built > self.max_age_s and now - self._attempted >= self.tick_s:
                self._refresh_in_background()
        elif self._needs_fetch():
            async with self._lock:
                # Serve-stale: a reader that waited out the fetch in front of it takes
                # that value. Its age counts from the fetch's start, so a slow fetch is
                # already past max_age_s and would otherwise be run a second time.
                served = self.stale_after_s is not None and self._value is not None and self._dirty_seq == 0
                if not served and self._needs_fetch():  # another reader may have just fetched
                    await self._refresh("inline")
        assert self._value is not None
        return self._value, self.describe()

    def _refresh_in_background(self) -> None:
        """Start the one shared refresh a serve-stale read leaves behind."""
        if self._background is None or self._background.done():
            self._background = asyncio.get_running_loop().create_task(self._background_refresh())

    async def _background_refresh(self) -> None:
        try:
            async with self._lock:
                if self._needs_fetch():  # a tick may have refreshed while we waited
                    await self._refresh("background")
        except Exception as exc:  # noqa: BLE001 — recorded by _refresh; a read never sees it
            logger.warning(
                "⚠️ %s snapshot background refresh failed; still serving the last reading: %s",
                self.name, exc,
            )

    async def refresh(self, fetch: Optional[Callable[[], Awaitable[T]]] = None) -> T:
        """Fetch now (with ``fetch``, else the snapshot's own) and install it.

        For a caller that needs fresh data anyway; not a demand, so the tick
        stays idle unless someone reads. A fetch error propagates.
        """
        async with self._lock:
            return await self._refresh("shared", fetch)

    async def read_fresh(self, fetch: Optional[Callable[[], Awaitable[T]]] = None) -> T:
        """The value, fetched first only when missing, dirty or past ``max_age_s``.

        Not a demand, so the tick stays idle unless someone reads the endpoint.
        A fetch error propagates.
        """
        if self._needs_fetch():
            async with self._lock:
                if self._needs_fetch():
                    await self._refresh("shared", fetch)
        assert self._value is not None
        return self._value

    async def read_since(
        self, since: float, fetch: Optional[Callable[[], Awaitable[T]]] = None
    ) -> T:
        """The value of a fetch that *started* at or after ``since`` (monotonic).

        For loops that may share one fetch but must never act on data older
        than the moment they asked: ``max_age_s`` plays no part. Not a demand.
        A fetch error propagates.
        """
        async with self._lock:
            if self._value is None or self._dirty_seq > 0 or self._built < since:
                await self._refresh("shared", fetch)
        assert self._value is not None
        return self._value

    async def _refresh(
        self, reason: str, fetch: Optional[Callable[[], Awaitable[T]]] = None
    ) -> T:
        """Fetch, install and return the installed value. Caller holds ``self._lock``."""
        start_seq = self._seq
        start = time.monotonic()
        self._attempted = start
        built_at = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            value = await (fetch or self._fetch)()
        except Exception as exc:
            self._error = str(exc) or type(exc).__name__
            raise
        self._error = None
        # Writes that landed while the fetch was in flight are newer than it.
        newer = [(s, p) for s, p in self._patches if s > start_seq]
        for _, patch in newer:
            value = patch(value)
        self._patches = newer
        if self._dirty_seq <= start_seq:
            self._dirty_seq = 0
        self._value, self._built, self._built_at = value, start, built_at
        logger.debug("%s snapshot refreshed (%s) in %.2fs", self.name, reason, time.monotonic() - start)
        return value

    def update(self, patch: Callable[[T], T]) -> None:
        """Apply a write's read-back now, and to any fetch still in flight."""
        self._seq += 1
        self._patches.append((self._seq, patch))
        if self._value is not None:
            self._value = patch(self._value)

    def invalidate(self) -> None:
        """A write whose result isn't at hand: the next read refetches."""
        self._seq += 1
        self._dirty_seq = self._seq

    def describe(self) -> Dict[str, Any]:
        """The additive ``snapshot`` key a wired endpoint returns.

        A serve-stale snapshot adds ``stale`` and ``error`` (see the module doc).
        """
        age = max(0.0, time.monotonic() - self._built)
        meta: Dict[str, Any] = {"built_at": self._built_at, "age_seconds": round(age, 1)}
        if self.stale_after_s is not None:
            meta["stale"] = age > self.stale_after_s
            meta["error"] = self._error
        return meta

    async def tick_once(self) -> None:
        """Refetch if someone read recently and nobody just did."""
        if self.demand_window_s <= 0 or time.monotonic() - self._last_demand > self.demand_window_s:
            return
        async with self._lock:
            if self._value is not None and self._dirty_seq == 0 and (
                time.monotonic() - self._built < self.tick_s / 2
            ):
                return  # a read just fetched inline
            await self._refresh("tick")

    async def warm(self) -> None:
        """Fetch once at startup if nothing has yet, so a first reader doesn't pay
        for a cold upstream (the Modbus address rediscovery, 15-20 s).

        A concurrent first reader waits on the lock instead of starting a second
        cold fetch. Not a demand: ticks stay idle until something reads.
        """
        async with self._lock:
            if self._value is not None:
                return
            try:
                await self._refresh("warm")
            except Exception as exc:  # noqa: BLE001 — a failed warm-up leaves the first read to fetch
                logger.warning("⚠️ %s snapshot warm-up failed; the first read fetches inline: %s", self.name, exc)

    async def tick_forever(self) -> None:
        if self.demand_window_s <= 0:
            return  # no tick: refreshed only behind a read
        while True:
            await asyncio.sleep(self.tick_s)
            try:
                await self.tick_once()
            except Exception as exc:  # noqa: BLE001 — a failed tick must not end the loop
                logger.warning(
                    "⚠️ %s snapshot tick failed; reads past %.0fs %s: %s",
                    self.name, self.max_age_s,
                    "keep the last reading" if self.stale_after_s is not None else "fetch inline", exc,
                )

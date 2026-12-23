"""The Fleet API request count and the guard that keeps it inside the budget.

Tesla bills every request against a monthly free allowance. Each request is
counted here, per local day, *before* it is sent, so a crash can only
over-count. The counts live in the Tesla store beside the samples and survive
a restart.

:func:`evaluate` is the guard, and pure. It projects the month's requests from
the recent daily rate. While the projection stays under the owner's budget the
configured intervals apply. Once it reaches the budget, the intervals stretch
to spread the requests that are left evenly over the rest of the month. When
fewer are left than one read can use, reading stops until the next month.

A count that cannot be read raises: the caller must not read the car on an
unknown count.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from src._sqlite import connect as _sqlite_connect
from src.devices.car.tesla_settings import TeslaSettings
from src.local_time import HOME_TZ
from src.runtime_data import runtime_db_path

#: The Tesla store, shared with ``tesla_history``, which takes the path from here.
DEFAULT_DB_PATH = runtime_db_path(
    # term-app-exempt: the runtime-data folder slug every store here resolves its file under
    "home-automation", "tesla_history.sqlite3", env_var="TESLA_HISTORY_DB_PATH"
)

#: Tesla's published price of a Data request and monthly discount (docs/energy/tesla.md, "Cost").
USD_PER_REQUEST = 0.002
ALLOWANCE_USD = 10.0
ALLOWANCE_REQUESTS = round(ALLOWANCE_USD / USD_PER_REQUEST)

#: Vehicle list, state check and data: the most one read can send.
MAX_REQUESTS_PER_READ = 3
# A driving or charging read is one request; an idle one is a state check plus,
# when the car is online, the data.
_ACTIVE_READ_REQUESTS = 1
_IDLE_READ_REQUESTS = 2
# The daily rate is taken over a week, so one long trip does not look like a month of them.
_RATE_WINDOW_DAYS = 7
_DAY_S = 86400


class GuardState(str, Enum):
    """What the guard is doing to the sampler's intervals."""

    CLEAR = "clear"
    SLOWED = "slowed"
    PAUSED = "paused"


@dataclass(frozen=True)
class Usage:
    """Counted requests. ``recent`` covers the last week, from ``recent_since`` (epoch seconds)."""

    today: int = 0
    month: int = 0
    recent: int = 0
    recent_since: Optional[float] = None
    #: The first day ever counted; earlier requests are unknown to this app.
    counted_since: Optional[date] = None


@dataclass(frozen=True)
class BudgetStatus:
    """The month against the budget, and the intervals the sampler must keep."""

    guard: GuardState
    budget_requests: int
    projected_requests: int
    active_interval_s: int
    idle_interval_s: int


@contextmanager
def _connect(path: Optional[Path]) -> Iterator[sqlite3.Connection]:
    with _sqlite_connect(DEFAULT_DB_PATH, path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS request_counts (day TEXT PRIMARY KEY, requests INTEGER NOT NULL)"
        )
        yield conn


def _local_now(now: Optional[datetime]) -> datetime:
    return now if now is not None else datetime.now(HOME_TZ)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=HOME_TZ)


def record_request(now: Optional[datetime] = None, path: Optional[Path] = None) -> None:
    """Count one billed request on today's row."""
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO request_counts (day, requests) VALUES (?, 1)"
            " ON CONFLICT(day) DO UPDATE SET requests = requests + 1",
            (_local_now(now).date().isoformat(),),
        )
        conn.commit()


def load_usage(now: Optional[datetime] = None, path: Optional[Path] = None) -> Usage:
    """Today's, this month's and the last week's counts. A store that does not exist yet is not created."""
    target = Path(path) if path is not None else DEFAULT_DB_PATH
    if not target.exists():
        return Usage()
    today = _local_now(now).date()
    window_start = today - timedelta(days=_RATE_WINDOW_DAYS - 1)
    with _connect(target) as conn:
        first = conn.execute("SELECT MIN(day) FROM request_counts").fetchone()[0]
        if first is None:
            return Usage()

        def since(day: date) -> int:
            return conn.execute(
                "SELECT COALESCE(SUM(requests), 0) FROM request_counts WHERE day >= ?", (day.isoformat(),)
            ).fetchone()[0]

        counted_since = date.fromisoformat(first)
        return Usage(
            today=since(today),
            month=since(today.replace(day=1)),
            recent=since(window_start),
            recent_since=_midnight(max(window_start, counted_since)).timestamp(),
            counted_since=counted_since,
        )


def _month_seconds_left(now: datetime) -> float:
    first = now.date().replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    return _midnight(next_month).timestamp() - now.timestamp()


def _projected(settings: TeslaSettings, usage: Usage, now: datetime, seconds_left: float) -> int:
    if not settings.enabled or usage.recent_since is None:
        return usage.month
    # At least one whole day, so the first busy hour is not taken for the rate of a month.
    observed_s = max(_DAY_S, now.timestamp() - usage.recent_since)
    return usage.month + math.ceil(usage.recent / observed_s * seconds_left)


def evaluate(settings: TeslaSettings, usage: Usage, now: Optional[datetime] = None) -> BudgetStatus:
    """Decide the intervals for ``usage`` under ``settings`` (pure for a given ``now``)."""
    moment = _local_now(now)
    seconds_left = _month_seconds_left(moment)
    budget = math.floor(ALLOWANCE_REQUESTS * settings.budget_share)
    projected = _projected(settings, usage, moment, seconds_left)
    left = budget - usage.month
    active, idle = settings.active_interval_s, settings.idle_interval_s
    guard = GuardState.CLEAR
    if left < MAX_REQUESTS_PER_READ:
        guard = GuardState.PAUSED
    elif projected >= budget:
        pace_s = seconds_left / left
        active = max(active, math.ceil(pace_s * _ACTIVE_READ_REQUESTS))
        idle = max(idle, math.ceil(pace_s * _IDLE_READ_REQUESTS))
        if (active, idle) != (settings.active_interval_s, settings.idle_interval_s):
            guard = GuardState.SLOWED
    return BudgetStatus(
        guard=guard,
        budget_requests=budget,
        projected_requests=projected,
        active_interval_s=active,
        idle_interval_s=idle,
    )

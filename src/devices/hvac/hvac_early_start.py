"""Solar turn on: start a scheduled AC unit early on sustained solar surplus.

A unit that is off but whose schedule switches it on later today may start up
to :data:`LEAD` earlier when the solar surplus, averaged over
:data:`AVERAGE_WINDOW_S`, covers it. The start adds no compressor cycle: the
unit was going to start anyway, and nothing here ever switches it off again.

Pure decisions only. :mod:`app.webapp.automation` feeds the surplus readings,
asks its boost coordinator which candidate goes first, and writes to the unit.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from typing import Deque, Optional, Sequence, Tuple

from src._schedule_store import FireLatchPolicy, next_fire
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

#: How far ahead of its scheduled entry a unit may start.
LEAD = timedelta(hours=2)
#: How long the surplus is averaged, so a gap in the clouds starts nothing.
AVERAGE_WINDOW_S = 900.0
#: A longer silence than this breaks the average: what happened in it is unknown.
MAX_GAP_S = 300.0

#: One early start per unit and local day, kept across a restart.
EARLY_START_LATCH_POLICY = FireLatchPolicy(
    name="HVAC early start", file_name="hvac_early_start_last_fire.json", window="grace"
)


class SurplusAverage:
    """The mean surplus over the last :data:`AVERAGE_WINDOW_S`, once that much was seen."""

    def __init__(self) -> None:
        self._samples: Deque[Tuple[float, float]] = deque()
        self._since: Optional[float] = None

    def add(self, now_monotonic: float, surplus_w: Optional[float]) -> None:
        """Take one reading; ``None`` (no signal) adds nothing."""
        if surplus_w is None:
            return
        if not self._samples or now_monotonic - self._samples[-1][0] > MAX_GAP_S:
            self._samples.clear()
            self._since = now_monotonic
        self._samples.append((now_monotonic, surplus_w))
        while self._samples[0][0] < now_monotonic - AVERAGE_WINDOW_S:
            self._samples.popleft()

    def value(self, now_monotonic: float) -> Optional[float]:
        """The average in watts, or ``None`` while the window is not covered."""
        if self._since is None or now_monotonic - self._since < AVERAGE_WINDOW_S:
            return None
        if now_monotonic - self._samples[-1][0] > MAX_GAP_S:
            return None
        return sum(watts for _at, watts in self._samples) / len(self._samples)


def upcoming_on_entry(
    entries: Sequence[ScheduleEntry], now: datetime
) -> Optional[ScheduleEntry]:
    """The on-entry the unit may start early for, or ``None``.

    It must be the unit's very next entry, later today and within
    :data:`LEAD`. An off-entry before it would switch the unit off and on
    again, which is the extra compressor cycle an early start must not cause.
    """
    runs = [(run, entry) for entry in entries if (run := next_fire(entry, now)) is not None]
    if not runs:
        return None
    # At the same minute an off-entry sorts first and refuses the start.
    run, entry = min(runs, key=lambda item: (item[0], item[1].power))
    local = now.astimezone(HOME_TZ)
    if not entry.power or run.date() != local.date() or run.timestamp() - now.timestamp() > LEAD.total_seconds():
        return None
    return entry


def early_start_entry(
    *,
    unit: DeviceInfo,
    rule: Optional[TempRule],
    entries: Sequence[ScheduleEntry],
    now: datetime,
    average_surplus_w: Optional[float],
    surplus_on_w: float,
    started_today: bool,
) -> Optional[ScheduleEntry]:
    """The scheduled entry ``unit`` is a candidate to start early for, else ``None``.

    Like solar boost, the switch is inert while the unit's rule is off. An
    unknown average is no surplus.
    """
    if rule is None or not (rule.enabled and rule.early_start_enabled):
        return None
    if unit.power is not False or not unit.reachable or started_today:
        return None
    if average_surplus_w is None or average_surplus_w < surplus_on_w:
        return None
    return upcoming_on_entry(entries, now)

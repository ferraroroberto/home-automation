"""What an AC preset does to each room across one day, and what to expect.

Read-only: nothing here writes a store or sends a command.

* :func:`day_segments` walks one unit's schedules through a local day and
  returns the stretches between switches: on or off, the mode, and the
  temperature the unit aims for. While a rule is active for the mode that is
  the rule's target for the day (weekend targets on Saturday and Sunday), since
  the engine then steers the setpoint toward it; otherwise it is the set
  temperature the schedule applied. Where solar boost is on, ``boost_c`` is the
  target the unit moves to while there is surplus.
* The day starts where a load would find it: the entry that ran last before
  midnight sets the first stretch, so a unit switched on at 22:00 the evening
  before starts the day on.
* The expected room temperature is, until a thermal model exists, what the
  room recorded on a comparable past day: the same day kind, with the closest
  daily mean outdoor temperature. :func:`comparable_days` ranks the candidates;
  :func:`recorded_day` reads a day's hourly room temperatures.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src import telemetry
from src._schedule_store import runs_on
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.devices.hvac.hvac_presets import AcSettings, due_entry
from src.local_time import HOME_TZ

DAY_MINUTES = 24 * 60
#: How far back a comparable day is looked for: Open-Meteo's past window.
LOOKBACK_DAYS = 92
#: A day counts as recorded for a room with at least this many of its 24 hours.
MIN_RECORDED_HOURS = 20


@dataclass(frozen=True)
class Segment:
    """One stretch of the day in which the unit's plan does not change.

    ``start``/``end`` are minutes after local midnight. ``power`` is ``None``
    before the plan has said anything about the unit.
    """

    start: int
    end: int
    power: Optional[bool]
    mode: Optional[str]
    aim_c: Optional[float]
    #: ``rule`` when a temperature rule sets the aim, ``schedule`` otherwise.
    aim_source: Optional[str]
    boost_c: Optional[float]


def is_weekend(day: date) -> bool:
    return day.weekday() >= hvac.SATURDAY


def _minute(entry: ScheduleEntry) -> int:
    hours, minutes = (entry.time or "00:00").split(":")
    return int(hours) * 60 + int(minutes)


def _aim(rule: Optional[TempRule], power: Optional[bool], mode: Optional[str],
         set_c: Optional[float], day: date) -> Dict[str, Any]:
    if not power:
        return {"aim_c": None, "aim_source": None, "boost_c": None}
    target = hvac.target_for_mode(rule, mode, day) if rule is not None else None
    if target is None:
        return {"aim_c": set_c, "aim_source": "schedule" if set_c is not None else None, "boost_c": None}
    boost = None
    if rule is not None and rule.boost_enabled:
        boost = hvac.boosted_target(
            operation_mode=mode, target=target,
            boost_offset_c=rule.boost_offset_c, is_boosting=True,
        )
    return {"aim_c": target, "aim_source": "rule", "boost_c": boost}


@dataclass
class _Running:
    """What the unit's schedules have said so far through the day."""

    power: Optional[bool] = None
    mode: Optional[str] = None
    set_c: Optional[float] = None

    def apply(self, entry: ScheduleEntry) -> None:
        self.power = entry.power
        if entry.power:
            self.mode = entry.operation_mode or self.mode
            if entry.set_temperature is not None:
                self.set_c = entry.set_temperature


def _day_runs(
    entries: Sequence[ScheduleEntry], day: date
) -> Tuple[_Running, List[Tuple[int, ScheduleEntry]]]:
    """The state carried into ``day`` and the enabled entries that run in it, in order."""
    live = [entry for entry in entries if entry.enabled]
    midnight = datetime(day.year, day.month, day.day, tzinfo=HOME_TZ)
    carried = due_entry(live, midnight - timedelta(seconds=1))
    running = _Running()
    if carried is not None:
        running.apply(carried)
    runs = sorted(
        ((_minute(entry), index, entry) for index, entry in enumerate(live) if runs_on(entry, day)),
        key=lambda item: item[:2],
    )
    return running, [(minute, entry) for minute, _index, entry in runs]


def day_segments(
    rule: Optional[TempRule], entries: Sequence[ScheduleEntry], day: date
) -> List[Segment]:
    """The unit's plan for local ``day``, as back-to-back stretches from 00:00 to 24:00."""
    running, runs = _day_runs(entries, day)

    def stretch(start: int, end: int) -> Segment:
        return Segment(start, end, running.power, running.mode,
                       **_aim(rule, running.power, running.mode, running.set_c, day))

    stretches: List[Segment] = []
    start = 0
    for minute, entry in runs:
        if minute > start:
            stretches.append(stretch(start, minute))
            start = minute
        running.apply(entry)
    stretches.append(stretch(start, DAY_MINUTES))
    return _merged(stretches)


@dataclass(frozen=True)
class Point:
    """One schedule entry that runs on the day, as the page drags it.

    ``aim_c`` is what the unit aims for once the entry has run. ``aim_field``
    names what a change of that aim edits: ``set_temperature`` on the entry
    itself, or the rule's target field for the mode and day kind while the rule
    steers. ``None`` when the entry switches the unit off.
    """

    entry_id: str
    minute: int
    power: bool
    mode: Optional[str]
    aim_c: Optional[float]
    aim_source: Optional[str]
    aim_field: Optional[str]


def _rule_field(rule: TempRule, mode: Optional[str], day: date) -> Optional[str]:
    """The rule field :func:`hvac.target_for_mode` reads for ``mode`` on ``day``."""
    if mode in hvac.COOL_MODES:
        base = "cool_target"
    elif mode in hvac.HEAT_MODES:
        base = "heat_target"
    else:
        return None
    weekend = "weekend_" + base
    return weekend if is_weekend(day) and getattr(rule, weekend) is not None else base


def day_points(
    rule: Optional[TempRule], entries: Sequence[ScheduleEntry], day: date
) -> List[Point]:
    """Each enabled entry that runs on local ``day``, in the order it runs."""
    running, runs = _day_runs(entries, day)
    points: List[Point] = []
    for minute, entry in runs:
        running.apply(entry)
        aim = _aim(rule, running.power, running.mode, running.set_c, day)
        field: Optional[str] = None
        if entry.power:
            steered = aim["aim_source"] == "rule" and rule is not None
            field = _rule_field(rule, running.mode, day) if steered else "set_temperature"
        points.append(Point(
            entry_id=entry.id, minute=minute, power=entry.power,
            mode=running.mode if entry.power else None,
            aim_c=aim["aim_c"], aim_source=aim["aim_source"], aim_field=field,
        ))
    return points


def _merged(stretches: List[Segment]) -> List[Segment]:
    """Join neighbours that read the same, so a no-op entry draws no step."""
    merged: List[Segment] = []
    for stretch in stretches:
        if merged and _same(merged[-1], stretch):
            last = merged.pop()
            stretch = Segment(last.start, stretch.end, *_state(stretch))
        merged.append(stretch)
    return merged


def _state(segment: Segment) -> tuple:
    return (segment.power, segment.mode, segment.aim_c, segment.aim_source, segment.boost_c)


def _same(a: Segment, b: Segment) -> bool:
    # Off is off whatever mode the unit last had.
    if a.power is False and b.power is False:
        return True
    return _state(a) == _state(b)


def preset_units(settings: AcSettings) -> List[str]:
    """Every unit the preset says something about, in a stable order."""
    return sorted(set(settings.rules) | set(settings.schedules))


def plan_for_day(settings: AcSettings, day: date, unit_ids: Iterable[str]) -> Dict[str, Any]:
    """Each unit's stretches and draggable points for ``day``, in the API's dict form."""
    units: Dict[str, List[Dict[str, Any]]] = {}
    points: Dict[str, List[Dict[str, Any]]] = {}
    for unit_id in unit_ids:
        rule = settings.rules.get(unit_id)
        entries = settings.schedules.get(unit_id, [])
        units[unit_id] = [asdict(segment) for segment in day_segments(rule, entries, day)]
        points[unit_id] = [asdict(point) for point in day_points(rule, entries, day)]
    return {"units": units, "points": points}


# ------------------------------------------------------------- recorded days
def comparable_days(
    target: date,
    today: date,
    outdoor_means: Dict[date, Optional[float]],
    target_mean: Optional[float],
) -> List[date]:
    """Past days to try for the expected line, best first.

    Same day kind as ``target``, before ``today``, at most
    :data:`LOOKBACK_DAYS` back. With both means known the closest mean comes
    first; days without one follow, newest first. A tie goes to the newer day,
    whose house is the more like today's.
    """
    candidates = [
        today - timedelta(days=back)
        for back in range(1, LOOKBACK_DAYS + 1)
        if is_weekend(today - timedelta(days=back)) == is_weekend(target)
    ]

    def rank(day: date) -> tuple:
        mean = outdoor_means.get(day)
        if target_mean is None or mean is None:
            return (1, 0.0, -day.toordinal())
        return (0, abs(mean - target_mean), -day.toordinal())

    return sorted(candidates, key=rank)


def recorded_day(day: date, path: Optional[Path] = None) -> Dict[str, List[Optional[float]]]:
    """Each AC room's average temperature per local hour of ``day``.

    On the autumn change two clock hours share an index and are averaged; the
    hour the spring change skips stays ``None``.
    """
    start = datetime(day.year, day.month, day.day, tzinfo=HOME_TZ)
    end = start + timedelta(days=1)
    rows = telemetry.read_hourly_averages(
        domain="hvac", metric="room_temperature",
        since=int(start.timestamp()), until=int(end.timestamp()), path=path,
    )
    sums: Dict[str, List[List[float]]] = {}
    for row in rows:
        if row["avg_num"] is None:
            continue
        hour = datetime.fromtimestamp(row["hour_start"], HOME_TZ).hour
        sums.setdefault(row["entity_id"], [[] for _ in range(24)])[hour].append(float(row["avg_num"]))
    return {
        unit_id: [round(sum(v) / len(v), 1) if v else None for v in slots]
        for unit_id, slots in sums.items()
    }


def recorded_enough(recorded: Dict[str, List[Optional[float]]], unit_ids: Sequence[str]) -> bool:
    """Whether at least one of the units has the day well enough recorded."""
    return any(
        sum(1 for value in recorded.get(unit_id, []) if value is not None) >= MIN_RECORDED_HOURS
        for unit_id in unit_ids
    )

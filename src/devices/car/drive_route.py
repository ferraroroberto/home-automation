"""A drive's route from its trail points: who was aboard, where it stopped, how fast (pure).

The points of a drive are those from its window: the parked read before it
(``anchor_ts``, else its start) to the read that closed it. Inside that
window:

* **The car** (device ``car``) always counts: its reads give a coarse route.
* **A phone** counts as aboard when its points follow the car's. Each phone
  point read within :data:`_MATCH_DT_S` of a car point must lie within the
  distance the car could have covered in that time. With fewer than
  :data:`_MIN_COMPARED` such points, a phone that covered roughly the drive's
  distance counts instead. A phone that was elsewhere is kept with its points
  but not drawn.
* **The trail shown** is each phone aboard (both, when both were), or the
  car's when no phone was.

A **stop** is a run of points that stays within :data:`_STOP_RADIUS_M` for at
least :data:`_STOP_MIN_S`, away from the two ends. The **top speed** is the
highest speed a shown point reported; the **average** is the mean of the
speeds the trail reported while moving. The car and a phone in move mode both
report at a steady pace, so that mean follows the time spent at each speed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence

from src.devices.car.trail import CAR_DEVICE, TrailPoint
from src.presence.presence_client import distance_m

# A phone point and a car point this far apart in time are compared.
_MATCH_DT_S = 150
# How far apart they may be: GPS and timing slack plus what the car covers at
# motorway speed in the time between them.
_MATCH_SLACK_M = 500.0
_MATCH_SPEED_MS = 40.0
# Below this many compared points the comparison says too little.
_MIN_COMPARED = 3
_MATCH_SHARE = 0.6
# With too few compared points, a phone whose path is this share of the drive
# (or more, up to the upper bound for GPS zigzag) went with it.
_PATH_SHARE_MIN, _PATH_SHARE_MAX = 0.5, 2.0
# A phone fix worse than this says little about the road taken.
_MAX_ACCURACY_M = 250.0
_STOP_RADIUS_M = 150.0
# Longer than a red light.
_STOP_MIN_S = 180
# Below this a reported speed is standing still, not moving slowly.
_MOVING_KMH = 3.0


@dataclass(frozen=True)
class Stop:
    start_ts: int
    end_ts: int
    lat: float
    lon: float


@dataclass(frozen=True)
class DeviceTrail:
    device: str
    points: List[TrailPoint]
    aboard: bool


@dataclass(frozen=True)
class DriveRoute:
    trails: List[DeviceTrail]
    stops: List[Stop] = field(default_factory=list)
    top_kmh: Optional[float] = None
    avg_kmh: Optional[float] = None

    @property
    def shown(self) -> List[DeviceTrail]:
        """The phones aboard, else the car."""
        phones = [t for t in self.trails if t.device != CAR_DEVICE and t.aboard]
        return phones or [t for t in self.trails if t.device == CAR_DEVICE]

    @property
    def recorded_by(self) -> List[str]:
        return [t.device for t in self.shown]


def _usable(point: TrailPoint) -> bool:
    return point.accuracy_m is None or point.accuracy_m <= _MAX_ACCURACY_M


def path_km(points: Sequence[TrailPoint]) -> float:
    return sum(distance_m(a.lat, a.lon, b.lat, b.lon) for a, b in zip(points, points[1:])) / 1000.0


def _trim_ends(points: List[TrailPoint]) -> List[TrailPoint]:
    """Drop the points that only sit at either end before or after the car moved.

    A phone keeps reporting while its owner walks to and from the car; the
    route begins at the last point near the first one and ends at the first
    point near the last one.
    """
    if len(points) < 3:
        return points
    first, last = points[0], points[-1]
    start = 0
    while start + 1 < len(points) and distance_m(first.lat, first.lon, points[start + 1].lat,
                                                 points[start + 1].lon) <= _STOP_RADIUS_M:
        start += 1
    end = len(points) - 1
    while end - 1 > start and distance_m(last.lat, last.lon, points[end - 1].lat,
                                         points[end - 1].lon) <= _STOP_RADIUS_M:
        end -= 1
    return points[start:end + 1]


def _aboard(phone: Sequence[TrailPoint], car: Sequence[TrailPoint], km: Optional[float]) -> bool:
    compared = matched = 0
    for point in phone:
        nearest = min(car, key=lambda c: abs(c.ts - point.ts), default=None)
        if nearest is None or abs(nearest.ts - point.ts) > _MATCH_DT_S:
            continue
        compared += 1
        allowed = _MATCH_SLACK_M + abs(nearest.ts - point.ts) * _MATCH_SPEED_MS
        if distance_m(point.lat, point.lon, nearest.lat, nearest.lon) <= allowed:
            matched += 1
    if compared >= _MIN_COMPARED:
        return matched / compared >= _MATCH_SHARE
    if not km or len(phone) < 2:
        return False
    return _PATH_SHARE_MIN <= path_km(phone) / km <= _PATH_SHARE_MAX


def find_stops(points: Sequence[TrailPoint]) -> List[Stop]:
    """Runs of points that stay put for :data:`_STOP_MIN_S` or more, away from the ends."""
    stops: List[Stop] = []
    i = 0
    while i < len(points):
        j = i
        while j + 1 < len(points) and distance_m(points[i].lat, points[i].lon,
                                                 points[j + 1].lat, points[j + 1].lon) <= _STOP_RADIUS_M:
            j += 1
        run = points[i:j + 1]
        if i > 0 and j < len(points) - 1 and run[-1].ts - run[0].ts >= _STOP_MIN_S:
            stops.append(Stop(start_ts=run[0].ts, end_ts=run[-1].ts,
                              lat=sum(p.lat for p in run) / len(run), lon=sum(p.lon for p in run) / len(run)))
        i = j + 1
    return stops


def build_route(points: Sequence[TrailPoint], km: Optional[float]) -> DriveRoute:
    """The route of one drive from the points of its window (any order, any device)."""
    by_device: Dict[str, List[TrailPoint]] = {}
    for point in sorted(points, key=lambda p: p.ts):
        if _usable(point):
            by_device.setdefault(point.device, []).append(point)
    car = by_device.get(CAR_DEVICE, [])
    trails = []
    for device, device_points in sorted(by_device.items()):
        trimmed = _trim_ends(device_points)
        aboard = device == CAR_DEVICE or _aboard(trimmed, car, km)
        trails.append(DeviceTrail(device=device, points=trimmed, aboard=aboard))
    route = DriveRoute(trails=trails)
    shown = route.shown
    if not shown:
        return route
    primary = max(shown, key=lambda t: len(t.points)).points
    stops = find_stops(primary)
    moving = [p.speed_kmh for p in primary if p.speed_kmh is not None and p.speed_kmh >= _MOVING_KMH]
    speeds = [p.speed_kmh for t in shown for p in t.points if p.speed_kmh is not None]
    return DriveRoute(
        trails=trails,
        stops=stops,
        top_kmh=round(max(speeds), 1) if speeds else None,
        avg_kmh=round(sum(moving) / len(moving), 1) if moving else None,
    )


def summary(route: DriveRoute, labels: Mapping[str, str]) -> Dict[str, object]:
    """What a drive row shows: the stop count, the speeds and who recorded the route."""
    shown_points = sum(len(t.points) for t in route.shown)
    return {
        "has_route": shown_points >= 2,
        "stops": len(route.stops),
        "top_kmh": route.top_kmh,
        "avg_kmh": route.avg_kmh,
        "recorded_by": [labels.get(d, d) for d in route.recorded_by] if shown_points >= 2 else [],
    }

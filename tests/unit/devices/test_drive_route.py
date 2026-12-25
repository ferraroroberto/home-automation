"""A drive's route from synthetic trail points: who was aboard, its stops and speeds."""

from __future__ import annotations

from src.devices.car import drive_route as dr
from src.devices.car.trail import CAR_DEVICE, TrailPoint

T0 = 1_760_000_000
# 0.01 degree of latitude is about 1.1 km; these points are on no real road.
_STEP_DEG = 0.01


def _line(device: str, *, every_s: int, minutes: int, lat0: float = 10.0, speed: float = 60.0,
          start_s: int = 0) -> list[TrailPoint]:
    """Points heading north at one degree-step per minute, from ``lat0``."""
    return [
        TrailPoint(device, T0 + start_s + t, lat0 + _STEP_DEG * t / 60, 20.0, speed_kmh=speed)
        for t in range(0, minutes * 60 + 1, every_s)
    ]


def test_a_phone_that_follows_the_car_is_aboard_and_shown() -> None:
    car = _line(CAR_DEVICE, every_s=240, minutes=20)
    phone = _line("phone-a", every_s=30, minutes=20, speed=66.0)
    route = dr.build_route(car + phone, km=22.0)

    assert route.recorded_by == ["phone-a"]
    [shown] = route.shown
    assert shown.aboard and len(shown.points) == len(phone)
    assert route.top_kmh == 66.0 and route.avg_kmh == 66.0


def test_both_phones_aboard_are_both_shown_and_one_elsewhere_is_kept_unshown() -> None:
    car = _line(CAR_DEVICE, every_s=240, minutes=20)
    a = _line("phone-a", every_s=30, minutes=20)
    b = _line("phone-b", every_s=45, minutes=20)
    assert dr.build_route(car + a + b, km=22.0).recorded_by == ["phone-a", "phone-b"]

    elsewhere = _line("phone-b", every_s=45, minutes=20, lat0=30.0)
    route = dr.build_route(car + a + elsewhere, km=22.0)
    assert route.recorded_by == ["phone-a"]
    kept = {t.device: t for t in route.trails}["phone-b"]
    assert not kept.aboard and kept.points


def test_with_no_phone_aboard_the_car_draws_the_coarse_route() -> None:
    car = _line(CAR_DEVICE, every_s=240, minutes=20, speed=48.0)
    route = dr.build_route(car + _line("phone-a", every_s=30, minutes=20, lat0=30.0), km=22.0)
    assert route.recorded_by == [CAR_DEVICE]
    assert dr.summary(route, {CAR_DEVICE: "Car"}) == {
        "has_route": True, "stops": 0, "top_kmh": 48.0, "avg_kmh": 48.0, "recorded_by": ["Car"],
    }


def test_without_car_points_a_phone_covering_the_drive_distance_is_aboard() -> None:
    phone = _line("phone-a", every_s=30, minutes=20)  # ~22 km north
    assert dr.build_route(phone, km=22.0).recorded_by == ["phone-a"]
    assert dr.build_route(phone, km=200.0).recorded_by == []


def test_a_long_pause_mid_drive_is_a_stop_and_the_ends_are_not() -> None:
    there = _line("phone-a", every_s=30, minutes=10)
    stay = [TrailPoint("phone-a", there[-1].ts + 60 * i, there[-1].lat, 20.0, speed_kmh=0.0) for i in range(1, 7)]
    back = _line("phone-a", every_s=30, minutes=10, lat0=there[-1].lat, start_s=stay[-1].ts - T0 + 30)
    # Walking to the car and away from it: the points sit at either end.
    lead = [TrailPoint("phone-a", T0 - 300 + 60 * i, 10.0, 20.0, speed_kmh=0.0) for i in range(5)]
    tail = [TrailPoint("phone-a", back[-1].ts + 60 * i, back[-1].lat, 20.0, speed_kmh=0.0) for i in range(1, 6)]
    route = dr.build_route(lead + there + stay + back + tail, km=22.0)

    [stop] = route.stops
    assert stop.end_ts - stop.start_ts >= 300
    assert abs(stop.lat - there[-1].lat) < 0.001
    # The standing points count for neither speed.
    assert route.avg_kmh == 60.0


def test_a_poor_fix_is_left_out() -> None:
    car = _line(CAR_DEVICE, every_s=240, minutes=20)
    blurred = [TrailPoint("phone-a", p.ts, p.lat, p.lon, accuracy_m=2000.0) for p in _line(
        "phone-a", every_s=30, minutes=20)]
    route = dr.build_route(car + blurred, km=22.0)
    assert route.recorded_by == [CAR_DEVICE]


def test_a_drive_with_no_points_has_no_route() -> None:
    route = dr.build_route([], km=5.0)
    assert dr.summary(route, {}) == {
        "has_route": False, "stops": 0, "top_kmh": None, "avg_kmh": None, "recorded_by": [],
    }

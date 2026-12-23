"""Unit tests for the seasonal clear-sky ceiling (``src.energy.solar.solar_ceiling``).

Coordinates are invented: a northern site, its southern mirror, and the
time zones they are read in. Nothing here reads the real config.
"""

from __future__ import annotations

import dataclasses
from datetime import date, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

from src.energy.solar.pv_system_config import PvArray, PvHorizonPoint, PvSystemConfig
from src.energy.solar.solar_ceiling import (
    EXCLUDED_IMPLAUSIBLE,
    EXCLUDED_IN_PROGRESS,
    EXCLUDED_INCOMPLETE,
    EXCLUDED_NEAR_ZERO,
    ceiling_report,
    day_ceiling,
    summer_solstice,
)

_LAT, _LON, _TZ = 46.0, 9.0, ZoneInfo("Europe/Zurich")
_SOUTH_LAT, _SOUTH_LON, _SOUTH_TZ = -34.0, 151.0, ZoneInfo("Australia/Sydney")
_SYSTEM = PvSystemConfig(arrays=[PvArray(kwp=5.0, tilt_deg=30.0, azimuth_deg=0.0)])
_NORTH_FACING = PvSystemConfig(arrays=[PvArray(kwp=5.0, tilt_deg=30.0, azimuth_deg=180.0)])


def _year(system: PvSystemConfig, lat: float, lon: float, tz: ZoneInfo, year: int = 2025) -> Dict[date, float]:
    out = {}
    day = date(year, 1, 1)
    while day.year == year:
        out[day] = day_ceiling(system, lat, lon, day, tz).kwh
        day += timedelta(days=1)
    return out


def _days_apart(a: date, b: date) -> int:
    return abs((a - b).days)


def test_summer_solstice_is_about_the_yearly_maximum() -> None:
    year = _year(_SYSTEM, _LAT, _LON, _TZ)
    assert year[date(2025, 6, 21)] >= 0.98 * max(year.values())


def test_winter_solstice_is_the_yearly_minimum() -> None:
    year = _year(_SYSTEM, _LAT, _LON, _TZ)
    lowest = min(year, key=year.get)
    assert _days_apart(lowest, date(2025, 12, 21)) <= 7
    assert year[date(2025, 12, 21)] <= 1.01 * year[lowest]


def test_the_southern_hemisphere_mirrors_the_seasons() -> None:
    # Facing the equator there means facing north.
    year = _year(_NORTH_FACING, _SOUTH_LAT, _SOUTH_LON, _SOUTH_TZ)
    assert summer_solstice(2025, _SOUTH_LAT) == date(2025, 12, 21)
    assert year[date(2025, 12, 21)] >= 0.98 * max(year.values())
    assert _days_apart(min(year, key=year.get), date(2025, 6, 21)) <= 7


def test_peak_stays_below_nameplate_and_the_day_is_plausible() -> None:
    june = day_ceiling(_SYSTEM, _LAT, _LON, date(2025, 6, 21), _TZ)
    december = day_ceiling(_SYSTEM, _LAT, _LON, date(2025, 12, 21), _TZ)
    assert 0 < december.peak_kw < june.peak_kw < 5.0
    # Clear-sky kWh per kWp per day sits in single digits at mid-latitudes.
    assert 3.0 < june.kwh / 5.0 < 9.0
    assert december.daylight_s < june.daylight_s


def test_a_config_change_changes_the_ceiling() -> None:
    day = date(2025, 3, 20)
    base = day_ceiling(_SYSTEM, _LAT, _LON, day, _TZ).kwh
    doubled = dataclasses.replace(_SYSTEM, arrays=[PvArray(kwp=10.0, tilt_deg=30.0, azimuth_deg=0.0)])
    assert day_ceiling(doubled, _LAT, _LON, day, _TZ).kwh == pytest.approx(2 * base)
    steeper = dataclasses.replace(_SYSTEM, arrays=[PvArray(kwp=5.0, tilt_deg=60.0, azimuth_deg=0.0)])
    assert day_ceiling(steeper, _LAT, _LON, day, _TZ).kwh != pytest.approx(base)
    derated = dataclasses.replace(_SYSTEM, performance_ratio=0.4)
    assert day_ceiling(derated, _LAT, _LON, day, _TZ).kwh == pytest.approx(base / 2)


def test_a_migrated_thermal_ratio_gives_the_same_ceiling_as_the_combined_one() -> None:
    day = date(2025, 8, 1)
    combined = dataclasses.replace(_SYSTEM, performance_ratio=0.8)
    migrated = dataclasses.replace(_SYSTEM, performance_ratio=0.8 / 0.94, thermal_model_enabled=True)
    assert day_ceiling(migrated, _LAT, _LON, day, _TZ).kwh == pytest.approx(
        day_ceiling(combined, _LAT, _LON, day, _TZ).kwh
    )


def test_the_horizon_profile_counts_only_when_armed() -> None:
    day = date(2025, 12, 21)
    wall = [PvHorizonPoint(azimuth_deg=a, elevation_deg=25.0) for a in (0.0, 90.0, 180.0, 270.0)]
    base = day_ceiling(_SYSTEM, _LAT, _LON, day, _TZ).kwh
    stored = dataclasses.replace(_SYSTEM, horizon_profile=wall)
    armed = dataclasses.replace(stored, horizon_profile_enabled=True)
    assert day_ceiling(stored, _LAT, _LON, day, _TZ).kwh == pytest.approx(base)
    assert day_ceiling(armed, _LAT, _LON, day, _TZ).kwh < 0.5 * base


# ------------------------------------------------------------------ report

_TODAY = date(2025, 11, 20)


def _bucket(day: date, kwh: float, coverage_h: float = 24.0, partial: bool = False,
            missing: bool = False) -> Dict[str, Any]:
    return {
        "key": day.isoformat(), "pv_wh": kwh * 1000.0, "pv_seconds": coverage_h * 3600.0,
        "partial": partial, "pv_missing": missing,
    }


def _report(buckets: List[Dict[str, Any]], installed_on: Optional[date] = None) -> Dict[str, Any]:
    system = dataclasses.replace(_SYSTEM, installed_on=installed_on)
    return ceiling_report(system, _LAT, _LON, buckets, _TODAY, _TZ)


def _day(report: Dict[str, Any], day: date) -> Dict[str, Any]:
    return next(d for d in report["days"] if d["date"] == day.isoformat())


def _ceiling(day: date) -> float:
    return day_ceiling(_SYSTEM, _LAT, _LON, day, _TZ).kwh


def test_report_names_today_against_the_solstice() -> None:
    report = _report([])
    assert report["available"] is True
    assert report["solstice"]["date"] == "2025-06-21"
    assert 0.2 < report["today"]["share_of_solstice"] < 0.6
    assert report["today"]["peak_kw"] < report["system"]["kwp"]
    assert len(report["days"]) == 365


def test_a_measured_day_reads_as_a_share_of_its_own_ceiling() -> None:
    day = _TODAY - timedelta(days=1)
    report = _report([_bucket(day, 0.9 * _ceiling(day))])
    assert report["yesterday"]["share"] == pytest.approx(0.9, abs=0.002)
    assert report["recent"]["mean_share"] == pytest.approx(0.9, abs=0.002)
    assert report["recent"]["counted"] == 1


def test_a_real_low_sun_day_is_kept() -> None:
    day = _TODAY - timedelta(days=2)
    report = _report([_bucket(day, 0.1 * _ceiling(day))])
    assert _day(report, day)["share"] == pytest.approx(0.1, abs=0.002)
    assert _day(report, day)["excluded"] is None


@pytest.mark.parametrize(
    "bucket_kwargs, share, reason",
    [
        ({"coverage_h": 3.0}, 0.9, EXCLUDED_INCOMPLETE),
        ({"partial": True}, 0.9, EXCLUDED_INCOMPLETE),
        ({}, 0.005, EXCLUDED_NEAR_ZERO),
        ({}, 1.5, EXCLUDED_IMPLAUSIBLE),
    ],
)
def test_outliers_are_left_out_and_counted(bucket_kwargs: Dict[str, Any], share: float, reason: str) -> None:
    day = _TODAY - timedelta(days=3)
    report = _report([_bucket(day, share * _ceiling(day), **bucket_kwargs)])
    record = _day(report, day)
    assert record["share"] is None and record["excluded"] == reason
    assert report["excluded_counts"] == {reason: 1}
    assert report["recent"]["counted"] == 0


def test_days_before_the_installation_are_not_compared() -> None:
    before = _TODAY - timedelta(days=10)
    after = _TODAY - timedelta(days=5)
    report = _report(
        [_bucket(before, 0.8 * _ceiling(before)), _bucket(after, 0.8 * _ceiling(after))],
        installed_on=_TODAY - timedelta(days=7),
    )
    assert _day(report, before)["measured_kwh"] is None
    assert _day(report, after)["share"] == pytest.approx(0.8, abs=0.002)
    assert report["installed_on"] == (_TODAY - timedelta(days=7)).isoformat()
    assert report["excluded_counts"] == {}


def test_today_is_in_progress_never_a_share() -> None:
    report = _report([_bucket(_TODAY, 3.0)])
    record = _day(report, _TODAY)
    assert record["excluded"] == EXCLUDED_IN_PROGRESS and record["share"] is None
    assert report["excluded_counts"] == {}


def test_a_day_with_no_pv_reading_is_simply_absent() -> None:
    day = _TODAY - timedelta(days=4)
    record = _day(_report([_bucket(day, 0.0, missing=True)]), day)
    assert record["measured_kwh"] is None and record["excluded"] is None

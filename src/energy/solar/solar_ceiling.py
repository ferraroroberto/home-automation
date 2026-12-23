"""The seasonal solar ceiling: the most a perfectly clear day could yield.

For any date, the array's best possible output follows from geometry alone —
the sun's path that day against each sub-array's tilt and azimuth. This module
turns that into kWh/day and the day's peak kW, normalises it to the summer
solstice (= 100%), and sets measured days against it, so a winter day reads as
"92% of what was possible today" rather than as a poor share of nameplate.

Weather never enters: the value is deterministic per date and configuration,
which is why it is cached. The method, its inputs and what it ignores are in
``docs/energy/solar-ceiling.md``.

Stdlib-only, like :mod:`src.energy.solar.sun_position`. UI-free.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.energy.solar.pv_forecast import (
    THERMAL_GAMMA_PER_C,
    THERMAL_NOCT_C,
    horizon_elevation_deg,
    thermal_derate,
)
from src.energy.solar.pv_system_config import (
    PvHorizonPoint,
    PvSystemConfig,
    system_loss_ratio,
)
from src.energy.solar.sun_position import sun_position
from src.local_time import HOME_TZ

# Integration step. Five minutes keeps the day total within a fraction of a
# percent of a fine integral while a full year stays a sub-second computation.
_STEP_S = 300

# Solar constant (W/m²) of the Laue / Meinel clear-sky beam model.
_SOLAR_CONSTANT_W = 1353.0
# Clear-sky atmospheric transmittance and its air-mass exponent (Laue 1970).
_TRANSMITTANCE = 0.7
_AIRMASS_EXPONENT = 0.678
# Sky-diffuse light on a horizontal surface, as a share of the horizontal beam.
_DIFFUSE_SHARE = 0.1
# Ground reflectance for the reflected share a tilted panel sees.
_ALBEDO = 0.2

# A clear day's afternoon air temperature across the year, as a sinusoid.
# Typical temperate values: the coldest-day figure sits a few weeks after the
# winter solstice. ±3 °C on either end moves a day's ceiling by about 1%, so a
# fixed curve is close enough without asking for local weather.
_WINTER_AIR_C = 8.0
_SUMMER_AIR_C = 30.0
_COLDEST_DAY_OF_YEAR_NORTH = 20

# Outlier rules for measured days, documented in docs/energy/solar-ceiling.md.
# A day whose PV feed reported for less than this share of its daylight is
# incomplete: its total is under-measured, not low.
MIN_DAYLIGHT_COVERAGE = 0.8
# Below this share of the ceiling, a fully covered day is a fault, not
# weather: even heavy overcast leaves several percent from the diffuse sky.
NEAR_ZERO_SHARE = 0.02
# Above this share, a reading is a meter glitch: the best clear days land
# near 100%.
IMPLAUSIBLE_SHARE = 1.3

EXCLUDED_IN_PROGRESS = "in_progress"
EXCLUDED_INCOMPLETE = "incomplete"
EXCLUDED_NEAR_ZERO = "near_zero"
EXCLUDED_IMPLAUSIBLE = "implausible"

# Measured days the card's "Last 30 days" figure averages over.
RECENT_DAYS = 30


@dataclass(frozen=True)
class DayCeiling:
    """One date's clear-sky ceiling."""

    kwh: float
    peak_kw: float
    # Seconds the sun spends above the horizon, the yardstick for feed coverage.
    daylight_s: int


# Every input the model reads, as a hashable value, so a config change is a
# new cache key and never serves a stale ceiling.
_ModelKey = Tuple[
    Tuple[Tuple[float, float, float], ...],  # (kwp, tilt_deg, azimuth_deg) per array
    float,  # system-loss-only performance ratio
    Tuple[Tuple[float, float], ...],  # armed horizon profile, () when off
    float,  # lat
    float,  # lon
    tzinfo,  # the local zone whose midnights bound a day
]


def model_key(system: PvSystemConfig, lat: float, lon: float, tz: tzinfo = HOME_TZ) -> _ModelKey:
    """The hashable inputs of :func:`day_ceiling` for one configuration."""
    horizon: Tuple[Tuple[float, float], ...] = ()
    if system.horizon_profile_enabled:
        horizon = tuple((p.azimuth_deg, p.elevation_deg) for p in system.horizon_profile)
    return (
        tuple((a.kwp, a.tilt_deg, a.azimuth_deg) for a in system.arrays),
        system_loss_ratio(system),
        horizon,
        float(lat),
        float(lon),
        tz,
    )


def summer_solstice(year: int, lat: float) -> date:
    """The day the sun stands highest at noon in this hemisphere."""
    return date(year, 6, 21) if lat >= 0 else date(year, 12, 21)


def seasonal_air_c(day: date, lat: float) -> float:
    """A clear day's afternoon air temperature on ``day``, from the fixed curve."""
    coldest = _COLDEST_DAY_OF_YEAR_NORTH if lat >= 0 else _COLDEST_DAY_OF_YEAR_NORTH + 182
    phase = 2.0 * math.pi * (day.timetuple().tm_yday - coldest) / 365.0
    mean = (_WINTER_AIR_C + _SUMMER_AIR_C) / 2.0
    swing = (_SUMMER_AIR_C - _WINTER_AIR_C) / 2.0
    return mean - swing * math.cos(phase)


def _clear_sky_beam_w(elevation_deg: float, day_of_year: int) -> float:
    """Direct-normal clear-sky irradiance (W/m²) at a solar elevation."""
    zenith_deg = 90.0 - elevation_deg
    # Kasten & Young (1989) relative air mass, finite at the horizon.
    air_mass = 1.0 / (
        math.cos(math.radians(zenith_deg)) + 0.50572 * (96.07995 - zenith_deg) ** -1.6364
    )
    # Earth–sun distance correction to the solar constant.
    eccentricity = 1.0 + 0.033 * math.cos(2.0 * math.pi * day_of_year / 365.0)
    return _SOLAR_CONSTANT_W * eccentricity * _TRANSMITTANCE ** (air_mass ** _AIRMASS_EXPONENT)


def _array_power_kw(
    key: _ModelKey, azimuth_deg: float, elevation_deg: float, day_of_year: int, air_c: float
) -> float:
    """Clear-sky AC power (kW) of every sub-array together at one sun position."""
    arrays, ratio, horizon, _lat, _lon, _tz = key
    zenith = math.radians(90.0 - elevation_deg)
    beam = _clear_sky_beam_w(elevation_deg, day_of_year)
    diffuse = _DIFFUSE_SHARE * beam * math.cos(zenith)
    global_h = beam * math.cos(zenith) + diffuse
    if horizon:
        profile = [PvHorizonPoint(azimuth_deg=a, elevation_deg=e) for a, e in horizon]
        if elevation_deg <= horizon_elevation_deg(profile, azimuth_deg):
            # An obstruction blocks the sun's disc, never the sky.
            beam = 0.0
    sun_az = math.radians(azimuth_deg)
    total = 0.0
    for kwp, tilt_deg, panel_az_deg in arrays:
        tilt = math.radians(tilt_deg)
        # The config's azimuth is south-relative; the sun's is from north.
        panel_az = math.radians(panel_az_deg + 180.0)
        cos_incidence = (
            math.cos(zenith) * math.cos(tilt)
            + math.sin(zenith) * math.sin(tilt) * math.cos(sun_az - panel_az)
        )
        plane_w = (
            beam * max(0.0, cos_incidence)
            + diffuse * (1.0 + math.cos(tilt)) / 2.0
            + _ALBEDO * global_h * (1.0 - math.cos(tilt)) / 2.0
        )
        total += kwp * plane_w / 1000.0 * ratio * thermal_derate(air_c, plane_w)
    return total


@lru_cache(maxsize=4096)
def _day_ceiling_cached(key: _ModelKey, day: date) -> DayCeiling:
    _arrays, _ratio, _horizon, lat, lon, tz = key
    start = datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=tz).timestamp()
    day_of_year = day.timetuple().tm_yday
    air_c = seasonal_air_c(day, lat)
    energy_kwh = 0.0
    peak_kw = 0.0
    daylight_s = 0
    # Sample each step at its midpoint, so the sum is a midpoint integral.
    ts = start + _STEP_S / 2.0
    while ts < end:
        sun = sun_position(ts, lat, lon)
        if sun.elevation_deg > 0:
            daylight_s += _STEP_S
            kw = _array_power_kw(key, sun.azimuth_deg, sun.elevation_deg, day_of_year, air_c)
            energy_kwh += kw * _STEP_S / 3600.0
            peak_kw = max(peak_kw, kw)
        ts += _STEP_S
    return DayCeiling(kwh=energy_kwh, peak_kw=peak_kw, daylight_s=daylight_s)


def day_ceiling(
    system: PvSystemConfig, lat: float, lon: float, day: date, tz: tzinfo = HOME_TZ
) -> DayCeiling:
    """The clear-sky ceiling for one local date of ``tz``."""
    return _day_ceiling_cached(model_key(system, lat, lon, tz), day)


def _measured(
    bucket: Optional[Dict[str, Any]], ceiling: DayCeiling
) -> Tuple[Optional[float], Optional[str]]:
    """``(measured_kwh, excluded_reason)`` for one past day's history bucket."""
    if bucket is None or bucket.get("pv_missing"):
        return None, None
    measured = float(bucket.get("pv_wh") or 0.0) / 1000.0
    coverage = float(bucket.get("pv_seconds") or 0.0) / max(1, ceiling.daylight_s)
    if bucket.get("partial") or coverage < MIN_DAYLIGHT_COVERAGE:
        return measured, EXCLUDED_INCOMPLETE
    if ceiling.kwh <= 0:
        return measured, None
    share = measured / ceiling.kwh
    if share < NEAR_ZERO_SHARE:
        return measured, EXCLUDED_NEAR_ZERO
    if share > IMPLAUSIBLE_SHARE:
        return measured, EXCLUDED_IMPLAUSIBLE
    return measured, None


def _day_record(
    key: _ModelKey,
    day: date,
    today: date,
    bucket: Optional[Dict[str, Any]],
    installed_on: Optional[date],
) -> Dict[str, Any]:
    ceiling = _day_ceiling_cached(key, day)
    measured: Optional[float] = None
    excluded: Optional[str] = None
    if day < today and (installed_on is None or day >= installed_on):
        measured, excluded = _measured(bucket, ceiling)
    elif day == today and bucket is not None and not bucket.get("pv_missing"):
        measured = float(bucket.get("pv_wh") or 0.0) / 1000.0
        excluded = EXCLUDED_IN_PROGRESS
    share = None
    if measured is not None and excluded is None and ceiling.kwh > 0:
        share = round(measured / ceiling.kwh, 3)
    return {
        "date": day.isoformat(),
        "ceiling_kwh": round(ceiling.kwh, 2),
        "measured_kwh": None if measured is None else round(measured, 2),
        "share": share,
        "excluded": excluded,
    }


def _dates(first: date, last: date) -> Iterable[date]:
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


def ceiling_report(
    system: PvSystemConfig,
    lat: float,
    lon: float,
    daily_buckets: List[Dict[str, Any]],
    today: date,
    tz: tzinfo = HOME_TZ,
) -> Dict[str, Any]:
    """The Seasonal ceiling card's payload for ``today``.

    ``daily_buckets`` are :func:`src.energy.meters.energy_history.aggregate` daily
    buckets (local-date ``key``, ``pv_wh``, ``pv_seconds``, ``partial``,
    ``pv_missing``). ``days`` covers today's calendar year; a measured day
    carries a ``share`` of its own ceiling unless an outlier rule names it in
    ``excluded``.
    """
    key = model_key(system, lat, lon, tz)
    by_date = {str(b.get("key")): b for b in daily_buckets}
    installed_on = system.installed_on

    def record(day: date) -> Dict[str, Any]:
        return _day_record(key, day, today, by_date.get(day.isoformat()), installed_on)

    days = [record(d) for d in _dates(date(today.year, 1, 1), date(today.year, 12, 31))]
    today_ceiling = _day_ceiling_cached(key, today)
    solstice = summer_solstice(today.year, lat)
    solstice_kwh = _day_ceiling_cached(key, solstice).kwh
    recent = [record(today - timedelta(days=n)) for n in range(RECENT_DAYS, 0, -1)]
    counted = [r for r in recent if r["share"] is not None]
    best = max(counted, key=lambda r: r["share"]) if counted else None

    excluded_counts: Dict[str, int] = {}
    for r in days:
        reason = r["excluded"]
        if reason and reason != EXCLUDED_IN_PROGRESS:
            excluded_counts[reason] = excluded_counts.get(reason, 0) + 1

    return {
        "available": True,
        "today": {
            "date": today.isoformat(),
            "kwh": round(today_ceiling.kwh, 2),
            "peak_kw": round(today_ceiling.peak_kw, 2),
            "share_of_solstice": round(today_ceiling.kwh / solstice_kwh, 3) if solstice_kwh > 0 else None,
        },
        "solstice": {"date": solstice.isoformat(), "kwh": round(solstice_kwh, 2)},
        "yesterday": recent[-1],
        "recent": {
            "days": RECENT_DAYS,
            "counted": len(counted),
            "mean_share": round(sum(r["share"] for r in counted) / len(counted), 3) if counted else None,
            "best": best,
        },
        "excluded_counts": excluded_counts,
        "installed_on": None if installed_on is None else installed_on.isoformat(),
        "days": days,
        "system": {
            "kwp": round(system.total_kwp, 2),
            "performance_ratio": system.performance_ratio,
            "system_loss_ratio": round(system_loss_ratio(system), 3),
            "thermal_model_enabled": system.thermal_model_enabled,
            "horizon_profile_enabled": system.horizon_profile_enabled,
            "thermal_model": {"gamma_per_c": THERMAL_GAMMA_PER_C, "noct_c": THERMAL_NOCT_C},
        },
    }

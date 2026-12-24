"""Tesla fixtures: sample ``/api/tesla``, ``/history`` and ``/sessions`` bodies and their stubs."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import Callable, Dict
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page

from tests.e2e.fixtures._routes import json_body


@pytest.fixture
def sample_tesla() -> Dict:
    """A configured car, awake and charging at home, read five minutes ago."""
    now = int(time.time())
    return {
        "configured": True,
        "sampler_enabled": True,
        "usable_kwh": 60,
        "sample": {
            "ts": now - 300,
            "battery_pct": 72.4,
            "range_km": 351.6,
            "charging_state": "Charging",
            "charger_power_kw": 7.2,
            "charge_energy_added_kwh": 12.4,
            "odometer_km": 15234.5,
            "shift_state": None,
            "speed_kmh": None,
            "at_home": True,
            "charging": True,
        },
        "state": "online",
        "awake": True,
        "checked_at": now - 300,
        # Synthetic coordinates: never a real place.
        "location": {"ts": now - 300, "lat": 10.5, "lon": 20.5, "place": "At home"},
    }


def tesla_settings_body() -> Dict:
    """``GET /api/settings/tesla``: collection on, the guard clear, the charger from config."""
    return {
        "configured": True,
        "credentials": {"client_id": True, "client_secret": True, "login": False},
        "settings": {
            "enabled": True, "active_interval_s": 240, "idle_interval_s": 1800,
            "usable_kwh": 60.0, "home_radius_m": 150.0, "budget_share": 0.8,
        },
        "limits": {
            "active_interval_s": {"min": 60, "max": 3600}, "idle_interval_s": {"min": 60, "max": 21600},
            "usable_kwh": {"min": 10, "max": 200}, "home_radius_m": {"min": 50, "max": 2000},
            "budget_share": {"min": 0.1, "max": 1.0},
        },
        "budget": {
            "guard": "clear", "budget_requests": 4000, "projected_requests": 2400,
            "active_interval_s": 240, "idle_interval_s": 1800,
            "today_requests": 41, "month_requests": 1210, "counted_since": "2026-01-05",
            "usd_per_request": 0.002, "allowance_usd": 10.0, "allowance_requests": 5000,
        },
        "charger": {"name": "V2C Trydan", "identified": True, "configured": True, "read": True},
    }


@pytest.fixture
def mock_tesla(page: Page) -> Callable[[Dict], None]:
    """Stub ``GET /api/tesla`` on ``page`` with ``body`` (over the autouse stub)."""
    def _install(body: Dict) -> None:
        page.route(
            "**/api/tesla",
            lambda route: route.fulfill(status=200, content_type="application/json", body=json_body(body)),
        )
    return _install


def _period_start(period: str, back: int = 0) -> str:
    """The local calendar start of the current week (Monday) or month, ``back`` periods ago.

    The browser runs on this machine, so its local calendar is this one.
    """
    today = date.today()
    if period == "week":
        return (today - timedelta(days=today.weekday() + 7 * back)).isoformat()
    month = today.month - 1 - back
    return date(today.year + month // 12, month % 12 + 1, 1).isoformat()


def _bucket(start: str, km: float, drive_kwh: float, charged: float, home: float,
            drives: int, sessions: int) -> Dict:
    return {
        "start": start + "T00:00:00+01:00", "km": km, "drive_kwh": drive_kwh, "drives": drives,
        "charged_kwh": charged, "charged_home_kwh": home, "charging_sessions": sessions,
        "kwh_per_100km": round(drive_kwh / km * 100, 1) if km and drive_kwh else None,
    }


@pytest.fixture
def sample_tesla_history() -> Callable[[str], Dict]:
    """A history body per period: this period and two before it, one with no charging."""
    def _body(period: str) -> Dict:
        return {
            "configured": True, "sampler_enabled": True, "period": period,
            "buckets": [
                _bucket(_period_start(period, 2), 120.0, 18.0, 0.0, 0.0, 4, 0),
                _bucket(_period_start(period, 1), 310.5, 49.7, 52.3, 40.1, 9, 3),
                _bucket(_period_start(period), 214.0, 34.2, 38.4, 30.2, 6, 2),
            ],
        }
    return _body


@pytest.fixture
def sample_tesla_sessions() -> Dict:
    """Two charging sessions (home, then away) and one drive, newest first."""
    now = int(time.time())
    return {
        "configured": True,
        "charging": [
            {"start_ts": now - 7200, "end_ts": now - 3600, "kwh_added": 9.1, "peak_kw": 7.4,
             "start_pct": 70.0, "end_pct": 85.0, "location": "home", "source": "car"},
            {"start_ts": now - 90000, "end_ts": now - 88000, "kwh_added": 29.3, "peak_kw": 120.0,
             "start_pct": 20.0, "end_pct": 70.0, "location": "away", "source": "car"},
        ],
        "drives": [
            {"start_ts": now - 10800, "end_ts": now - 9000, "km": 25.0, "start_pct": 80.0,
             "end_pct": 70.0, "energy_kwh": 6.0, "start_place": "Home", "end_place": "near Exampleton",
             "start_about": True, "end_about": False},
        ],
    }


def tesla_day_body(day: str) -> Dict:
    """One day: today with two drives and a charge, any other day with nothing."""
    body = {"configured": True, "sampler_enabled": True, "period": "day", "date": day,
            "buckets": [], "drives": [], "charging": []}
    if day != date.today().isoformat():
        return body
    morning = int(datetime.combine(date.today(), clock(8, 10)).timestamp())
    body["buckets"] = [_bucket(day, 31.0, 6.6, 9.1, 9.1, 2, 1)]
    body["drives"] = [
        {"start_ts": morning, "end_ts": morning + 1440, "km": 25.0, "start_pct": 80.0, "end_pct": 71.0,
         "energy_kwh": 5.4, "start_place": "Home", "end_place": "the office",
         "start_about": False, "end_about": False,
         "route": {"has_route": True, "stops": 1, "top_kmh": 92.0, "avg_kmh": 41.0,
                   "recorded_by": ["Person A", "Person B"]}},
        {"start_ts": morning + 30000, "end_ts": morning + 31800, "km": 6.0, "start_pct": 71.0, "end_pct": 69.0,
         "energy_kwh": 1.2, "start_place": "near Sampleford-upon-Example", "end_place": None,
         "start_about": True, "end_about": False,
         "route": {"has_route": False, "stops": 0, "top_kmh": None, "avg_kmh": None, "recorded_by": []}},
    ]
    body["charging"] = [
        {"start_ts": morning + 40000, "end_ts": morning + 45000, "kwh_added": 9.1, "peak_kw": 7.4,
         "start_pct": 69.0, "end_pct": 84.0, "location": "home", "source": "car"},
    ]
    return body


def tesla_route_body(start_ts: int) -> Dict:
    """A drive's route on synthetic points: two phones aboard, one elsewhere, one stop."""
    def _line(device: str, label: str, shown: bool, lat0: float) -> Dict:
        points = [[start_ts + 60 * i, lat0 + 0.002 * i, 20.0 + 0.001 * (i % 5), 40.0 + i] for i in range(25)]
        return {"device": device, "label": label, "aboard": shown, "shown": shown, "points": points}

    return {
        "configured": True,
        "trails": [
            {**_line("car", "Car", True, 10.0), "shown": False},
            _line("phone-a", "Person A", True, 10.0),
            _line("phone-b", "Person B", True, 10.0005),
            _line("phone-c", "Person C", False, 30.0),
        ],
        "stops": [{"start_ts": start_ts + 600, "end_ts": start_ts + 960, "lat": 10.02, "lon": 20.0,
                   "place": "Exampleton"}],
        "top_kmh": 92.0,
        "avg_kmh": 41.0,
    }


@pytest.fixture
def mock_tesla_history(page: Page) -> Callable[..., None]:
    """Stub ``GET /api/tesla/history`` (per period), ``/sessions`` and a drive's route on ``page``."""
    def _install(history: Callable[[str], Dict], sessions: Dict) -> None:
        def _history(route) -> None:
            query = parse_qs(urlsplit(route.request.url).query)
            period = query["period"][0]
            if period == "day":
                route.fulfill(status=200, content_type="application/json",
                              body=json_body(tesla_day_body(query["date"][0])))
                return
            route.fulfill(status=200, content_type="application/json", body=json_body(history(period)))

        page.route("**/api/tesla/history*", _history)
        page.route(
            "**/api/tesla/sessions*",
            lambda route: route.fulfill(status=200, content_type="application/json", body=json_body(sessions)),
        )

        def _route(route) -> None:
            start_ts = int(urlsplit(route.request.url).path.split("/")[-2])
            route.fulfill(status=200, content_type="application/json", body=json_body(tesla_route_body(start_ts)))

        page.route("**/api/tesla/drives/*/route", _route)
    return _install

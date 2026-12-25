"""API smoke for the Tesla read routes.

``GET /api/tesla``, ``/api/tesla/history`` and ``/api/tesla/sessions`` serve
the local store only: a request never reaches the Fleet API, and no route
under the prefix accepts anything but GET.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.webapp.routers.car.charger import CHARGER_SNAPSHOT
from src.devices.car import charger_client, tesla_budget, tesla_client, tesla_history
from src.devices.car.tesla_client import TeslaPosition, TeslaSample
from src.local_time import HOME_TZ
from src.presence.presence_places import PresencePlace
from tests.unit.devices._fake_charger import CHARGER_BODY


def _sample(ts: int, **over) -> TeslaSample:
    base = dict(ts=ts, battery_pct=80.0, range_km=400.0, charging_state="Disconnected",
                charger_power_kw=0.0, charge_energy_added_kwh=0.0, odometer_km=1000.0,
                shift_state=None, speed_kmh=None, at_home=True)
    base.update(over)
    return TeslaSample(**base)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp store, the car reported as configured, and Tesla unreachable."""
    db = tmp_path / "tesla_history.sqlite3"
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", db)
    monkeypatch.setattr("src.devices.car.tesla_auth.is_configured", lambda _cfg: True)

    async def _no_cloud(**_kw):
        raise AssertionError("a read route called the Fleet API")

    monkeypatch.setattr(tesla_client, "read_vehicle", _no_cloud)
    return db


def test_every_tesla_route_is_get_only() -> None:
    from app.webapp.routers.energy.tesla import router

    routes = [r for r in router.routes if isinstance(r, APIRoute)]
    assert len(routes) == len(router.routes)
    assert {r.path for r in routes} == {
        "/api/tesla", "/api/tesla/history", "/api/tesla/sessions", "/api/tesla/drives/{start_ts}/route",
    }
    for route in routes:
        assert route.methods <= {"GET", "HEAD"}, f"{route.path} accepts {route.methods}"


@pytest.mark.parametrize("path", ["/api/tesla", "/api/tesla/history", "/api/tesla/sessions"])
def test_post_to_tesla_is_refused(client: TestClient, store: Path, path: str) -> None:
    assert client.post(path).status_code == 405


def test_unconfigured_reports_hidden_and_opens_no_store(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "tesla_history.sqlite3"
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", db)
    monkeypatch.setattr("src.devices.car.tesla_auth.is_configured", lambda _cfg: False)

    body = client.get("/api/tesla").json()
    assert body["configured"] is False
    assert body["sample"] is None
    history = client.get("/api/tesla/history").json()
    assert (history["configured"], history["period"], history["buckets"]) == (False, "week", [])
    assert client.get("/api/tesla/sessions").json() == {"configured": False, "drives": [], "charging": []}
    assert not db.exists()


def test_configured_with_no_data_yet(client: TestClient, store: Path) -> None:
    body = client.get("/api/tesla").json()
    assert body["configured"] is True
    assert body["sample"] is None
    assert body["state"] is None
    assert body["usable_kwh"] > 0


def test_latest_sample_and_state_come_from_the_store(client: TestClient, store: Path) -> None:
    tesla_history.init_db()
    tesla_history.record_sample(_sample(1_700_000_000, battery_pct=71.0, range_km=355.5))
    tesla_history.record_status("asleep", "vehicle data returned HTTP 500", ts=1_700_000_600)

    body = client.get("/api/tesla").json()
    assert body["sample"]["battery_pct"] == 71.0
    assert body["sample"]["range_km"] == 355.5
    assert body["state"] == "asleep"
    assert body["checked_at"] == 1_700_000_600
    assert "error" not in body



@pytest.mark.parametrize(("lat", "at_home", "place"), [
    (40.0, True, "At home"),
    (10.5, False, "Example gym"),
    (12.0, False, "Away"),
    (12.0, None, None),
])
def test_the_card_gets_the_last_position_labelled_locally(
    client: TestClient, store: Path, monkeypatch: pytest.MonkeyPatch,
    lat: float, at_home: bool, place: str,
) -> None:
    monkeypatch.setattr("app.webapp.routers.energy.tesla.load_presence_places",
                        lambda: [PresencePlace("gym", "Example gym", 10.5, 20.5)])
    tesla_history.init_db()
    assert client.get("/api/tesla").json()["location"] is None

    tesla_history.record_position(TeslaPosition(1_700_000_000, lat, 20.5, at_home))

    location = client.get("/api/tesla").json()["location"]
    assert location == {"ts": 1_700_000_000, "lat": lat, "lon": 20.5, "place": place}


# Parked at home, a 25 km drive using 10 % (6 kWh), then a 9.1 kWh charge at
# home closed by a Complete read: one drive and one charging session.
_T0 = 1_760_000_000


def _seed_drive_and_charge() -> None:
    tesla_history.init_db()
    seq = [
        _sample(_T0),
        _sample(_T0 + 120, shift_state="D", speed_kmh=40.0, battery_pct=79.0, odometer_km=1001.0),
        _sample(_T0 + 1440, shift_state="P", battery_pct=70.0, odometer_km=1025.0),
        _sample(_T0 + 3600, battery_pct=70.0, odometer_km=1025.0, charging_state="Charging",
                charger_power_kw=7.4, charge_energy_added_kwh=0.5),
        _sample(_T0 + 8880, battery_pct=85.0, odometer_km=1025.0, charging_state="Complete",
                charge_energy_added_kwh=9.1),
    ]
    for s in seq:
        tesla_history.record_sample(s)
    tesla_history.refresh_sessions(tesla_history.TeslaHistoryConfig(usable_kwh=60.0))


@pytest.mark.parametrize("period", ["week", "month"])
def test_history_buckets_come_from_the_store(client: TestClient, store: Path, period: str) -> None:
    _seed_drive_and_charge()

    body = client.get(f"/api/tesla/history?period={period}").json()
    assert body["configured"] is True and body["period"] == period
    [bucket] = body["buckets"]
    assert bucket["km"] == pytest.approx(25.0)
    assert bucket["charged_kwh"] == pytest.approx(9.1)
    assert bucket["charged_home_kwh"] == pytest.approx(9.1)
    assert bucket["kwh_per_100km"] == pytest.approx(24.0)


def test_a_day_carries_its_own_figures_drives_and_charging(client: TestClient, store: Path) -> None:
    _seed_drive_and_charge()
    day = datetime.fromtimestamp(_T0 + 120, HOME_TZ).date()

    body = client.get(f"/api/tesla/history?period=day&date={day}").json()
    assert (body["period"], body["date"]) == ("day", day.isoformat())
    assert body["buckets"][0]["km"] == pytest.approx(25.0)
    [drive] = body["drives"]
    assert (drive["start_place"], drive["end_place"]) == ("Home", "Home")
    assert len(body["charging"]) == 1

    empty = client.get(f"/api/tesla/history?period=day&date={day - timedelta(days=3)}").json()
    assert empty["configured"] is True
    assert empty["buckets"] == empty["drives"] == empty["charging"] == []

    today = client.get("/api/tesla/history?period=day").json()
    assert today["date"] == datetime.now(HOME_TZ).date().isoformat()


@pytest.mark.parametrize("day", ["yesterday", "2026-02-30", "9999-12-31"])
def test_history_rejects_a_bad_date(client: TestClient, store: Path, day: str) -> None:
    assert client.get(f"/api/tesla/history?period=day&date={day}").status_code == 422


def test_history_rejects_an_unknown_period(client: TestClient, store: Path) -> None:
    assert client.get("/api/tesla/history?period=year").status_code == 422


def test_sessions_come_from_the_store_without_location_detail(client: TestClient, store: Path) -> None:
    _seed_drive_and_charge()

    body = client.get("/api/tesla/sessions?limit=5").json()
    assert body["configured"] is True
    [drive] = body["drives"]
    [charge] = body["charging"]
    assert drive["km"] == pytest.approx(25.0)
    assert charge["kwh_added"] == pytest.approx(9.1)
    assert charge["location"] == "home"
    for row in (drive, charge):
        assert not {"latitude", "longitude", "lat", "lon", "vin"} & set(row)


@pytest.mark.parametrize("limit", [0, 101])
def test_sessions_limit_is_bounded(client: TestClient, store: Path, limit: int) -> None:
    assert client.get(f"/api/tesla/sessions?limit={limit}").status_code == 422


_SECRETS = {
    "TESLA_CLIENT_ID": "client-id-value", "TESLA_CLIENT_SECRET": "client-secret-value",
    "TESLA_VIN": "vin-value", "TESLA_DOMAIN": "domain-value",
}


@pytest.fixture
def secrets_in_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list:
    """An app identity in the environment and a login on disk; returns every secret value."""
    monkeypatch.setattr("src.devices.car.tesla_auth.load_dotenv", lambda **_kw: None)
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    tokens = tmp_path / "tokens.json"
    tokens.write_text('{"access_token": "access-value", "refresh_token": "refresh-value"}', encoding="utf-8")
    monkeypatch.setenv("TESLA_TOKENS_PATH", str(tokens))
    return [*_SECRETS.values(), "access-value", "refresh-value"]


def test_settings_say_which_secrets_are_set_and_never_their_value(
    client: TestClient, secrets_in_env: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [client.get("/api/settings/tesla"), client.put("/api/settings/tesla", json={"enabled": True})]
    for answer in answers:
        assert answer.status_code == 200
        assert answer.json()["credentials"] == {"client_id": True, "client_secret": True, "login": True}
        for value in secrets_in_env:
            assert value not in answer.text

    monkeypatch.setenv("TESLA_CLIENT_SECRET", "")
    assert client.get("/api/settings/tesla").json()["credentials"]["client_secret"] is False


def test_a_saved_setting_is_echoed_and_reaches_the_car_card(client: TestClient, store: Path) -> None:
    body = client.put("/api/settings/tesla", json={"enabled": True, "idle_interval_s": 3600}).json()
    assert body["settings"]["enabled"] is True and body["settings"]["idle_interval_s"] == 3600
    assert body["settings"]["active_interval_s"] == 240
    assert client.get("/api/settings/tesla").json()["settings"] == body["settings"]
    assert client.get("/api/tesla").json()["sampler_enabled"] is True


@pytest.mark.parametrize("body", [{"idle_interval_s": 5}, {"budget_share": 2}])
def test_a_setting_out_of_range_is_refused(client: TestClient, body: dict) -> None:
    before = client.get("/api/settings/tesla").json()["settings"]
    assert client.put("/api/settings/tesla", json={"enabled": True, **body}).status_code == 400
    assert client.get("/api/settings/tesla").json()["settings"] == before


def test_the_budget_counts_requests_and_an_unreadable_count_is_unknown(client: TestClient) -> None:
    for _ in range(5):
        tesla_budget.record_request()
    budget = client.get("/api/settings/tesla").json()["budget"]
    assert (budget["today_requests"], budget["month_requests"], budget["guard"]) == (5, 5, "clear")
    assert (budget["budget_requests"], budget["allowance_requests"]) == (4000, 5000)

    tesla_budget.DEFAULT_DB_PATH.write_bytes(b"not a database" * 100)
    body = client.get("/api/settings/tesla").json()
    assert body["budget"] is None and body["settings"]["active_interval_s"] == 240


@pytest.mark.parametrize("answers", [True, False])
def test_the_settings_say_whether_the_charger_answers(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, answers: bool,
) -> None:
    named = {"name": "V2C Trydan", "identified": True}
    assert client.get("/api/settings/tesla").json()["charger"] == {**named, "configured": False, "read": False}

    async def status() -> charger_client.ChargerStatus:
        return charger_client.ChargerStatus(True, charger_client.parse_reading(CHARGER_BODY, "6", 1) if answers else None)

    monkeypatch.setattr(charger_client, "fetch_status", status)
    CHARGER_SNAPSHOT.reset()
    assert client.get("/api/settings/tesla").json()["charger"] == {**named, "configured": True, "read": answers}

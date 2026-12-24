"""Tesla client: read-only by construction, never wakes the car, never raises."""

from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src._backoff import BackoffTracker
from src.devices.car import tesla_auth
from src.devices.car import tesla_client as tc
from src.location_config import LocationConfig

ONLINE_DATA = {
    "response": {
        "charge_state": {
            "battery_level": 64, "battery_range": 200.0, "charging_state": "Charging",
            "charger_power": 7, "charge_energy_added": 3.25,
        },
        "drive_state": {"shift_state": None, "speed": None, "latitude": 40.0001, "longitude": -3.0001},
        "vehicle_state": {"odometer": 10_000.0},
    }
}


class _FakeResponse:
    def __init__(self, status: int, body: Dict[str, Any]) -> None:
        self.status = status
        self._body = body

    async def json(self, content_type: Any = None) -> Dict[str, Any]:
        return self._body

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


@pytest.fixture
def fake_api(monkeypatch):
    """Route the client's GETs to canned responses (longest prefix wins), recording each path."""
    calls: List[str] = []
    routes: Dict[str, _FakeResponse] = {}

    async def fake_get(session, config, path):
        calls.append(path)
        matches = [prefix for prefix in routes if path.startswith(prefix)]
        if not matches:
            raise AssertionError(f"unexpected path {path}")
        return routes[max(matches, key=len)]

    monkeypatch.setattr(tc, "_get", fake_get)
    monkeypatch.setattr(tc, "is_configured", lambda config: True)
    monkeypatch.setattr(tc, "_vehicle_id", None)
    monkeypatch.setattr(tc, "_backoff", BackoffTracker(base_s=60.0, max_s=1800.0))
    monkeypatch.setattr(tc, "load_location_config", lambda: LocationConfig(lat=40.0, lon=-3.0))
    routes["/api/1/vehicles/"] = _FakeResponse(200, {"response": {"state": "asleep"}})
    routes["/api/1/vehicles"] = _FakeResponse(200, {"response": [{"id_s": "42", "vin": "X"}]})
    return calls, routes


def test_client_exposes_read_methods_only() -> None:
    public = {
        name for name, obj in inspect.getmembers(tc, inspect.isfunction)
        if obj.__module__ == tc.__name__ and not name.startswith("_")
    }
    # ``at_home`` compares a position with the home location on this machine; it sends nothing.
    assert public == {"at_home", "parse_billed_session", "parse_vehicle_data",
                      "read_charging_history", "read_vehicle"}



_ROOT = Path(__file__).resolve().parents[2]
# Every Fleet API path the app may name, with path parameters as ``{}``. The two
# scopes would let a token command the car, so a new path has to be argued here.
_READ_PATHS = {"/api/1/vehicles", "/api/1/vehicles/{}", "/api/1/vehicles/{}/vehicle_data",
               "/api/1/dx/charging/history"}
# The only POSTs towards Tesla: the OAuth token and the one-off domain registration.
_ALLOWED_WRITES = {"src/devices/car/tesla_auth.py": ["session.post(TOKEN_URL"],
                   "src/list_tesla.py": ["session.post("]}


def _tesla_sources() -> Dict[str, str]:
    """Every module that is part of the Tesla client or talks to the Fleet API."""
    sources = {}
    for path in [*_ROOT.glob("src/**/*.py"), *_ROOT.glob("app/**/*.py")]:
        text = path.read_text(encoding="utf-8")
        name = path.relative_to(_ROOT).as_posix()
        if path.name.startswith(("tesla_", "supercharger_")) and name.startswith("src/") \
                or "fleet_base_url" in text or "/api/1/" in text:
            sources[name] = text
    return sources


def test_no_command_or_write_endpoint_exists() -> None:
    sources = _tesla_sources()
    assert {"src/devices/car/tesla_client.py", "src/devices/car/tesla_auth.py", "src/list_tesla.py"} <= set(sources)
    paths = set()
    for name, text in sources.items():
        for forbidden in ("/command/", "wake_up", "signed_command", "set_charg", "charge_start", "charge_stop"):
            assert forbidden not in text, f"{name}: {forbidden}"
        writes = re.findall(r"\.(?:post|put|patch|delete|request)\(", text)
        allowed = _ALLOWED_WRITES.get(name, [])
        assert len(writes) == len(allowed) and all(call in text for call in allowed), f"{name}: {writes}"
        for found in re.findall(r"/api/1/[A-Za-z0-9_/{}]+", text):
            path = re.sub(r"\{[^}]*\}", "{}", found)
            if name == "src/list_tesla.py" and path == "/api/1/partner_accounts":
                continue
            paths.add(path)
    assert paths == _READ_PATHS


def test_the_login_asks_for_the_charging_history_scope() -> None:
    assert "vehicle_charging_cmds" in tesla_auth.SCOPES.split()
    assert "vehicle_cmds" not in tesla_auth.SCOPES.split()


def test_asleep_car_is_not_woken_and_yields_no_sample(fake_api) -> None:
    calls, routes = fake_api
    routes["/api/1/vehicles/42/vehicle_data"] = _FakeResponse(200, ONLINE_DATA)

    reading = asyncio.run(tc.read_vehicle())

    assert reading.state == "asleep" and reading.sample is None
    assert not any("vehicle_data" in c or "wake" in c for c in calls)


def test_online_car_yields_a_metric_sample_without_coordinates(fake_api) -> None:
    _, routes = fake_api
    routes["/api/1/vehicles/42/vehicle_data"] = _FakeResponse(200, ONLINE_DATA)
    routes["/api/1/vehicles/"] = _FakeResponse(200, {"response": {"state": "online"}})

    reading = asyncio.run(tc.read_vehicle())

    sample = reading.sample
    assert reading.state == "online" and sample is not None
    assert sample.battery_pct == 64 and sample.charging
    assert sample.range_km == pytest.approx(321.87, abs=0.01)
    assert sample.odometer_km == pytest.approx(16_093.44)
    assert sample.at_home is True
    assert not {"latitude", "longitude"} & set(sample.to_dict())
    position = reading.position
    assert position is not None
    assert (position.lat, position.lon, position.ts, position.at_home) == (40.0001, -3.0001, sample.ts, True)
    assert "40.0001" not in repr(reading) and "-3.0001" not in repr(reading)


def test_a_read_without_a_position_carries_none(fake_api) -> None:
    _, routes = fake_api
    body = {"response": {**ONLINE_DATA["response"], "drive_state": {}}}
    routes["/api/1/vehicles/42/vehicle_data"] = _FakeResponse(200, body)
    routes["/api/1/vehicles/"] = _FakeResponse(200, {"response": {"state": "online"}})

    reading = asyncio.run(tc.read_vehicle())

    assert reading.sample is not None and reading.position is None


def test_state_only_read_skips_vehicle_data(fake_api) -> None:
    calls, routes = fake_api
    routes["/api/1/vehicles/"] = _FakeResponse(200, {"response": {"state": "online"}})
    reading = asyncio.run(tc.read_vehicle(with_data=False))
    assert reading.state == "online" and reading.sample is None
    assert not any("vehicle_data" in c for c in calls)


def test_unconfigured_makes_no_request(monkeypatch) -> None:
    monkeypatch.setattr(tc, "is_configured", lambda config: False)
    monkeypatch.setattr(tc, "_get", lambda *a: pytest.fail("no request expected"))
    assert asyncio.run(tc.read_vehicle()).state == "unconfigured"


def test_failure_backs_off_instead_of_raising(fake_api) -> None:
    calls, routes = fake_api
    routes["/api/1/vehicles"] = _FakeResponse(401, {})

    first = asyncio.run(tc.read_vehicle())
    second = asyncio.run(tc.read_vehicle())

    assert first.state == "error" and "401" in (first.error or "")
    assert second.state == "error" and "backing off" in (second.error or "")
    assert len(calls) == 1


def test_known_awake_reads_data_directly_and_408_means_asleep(fake_api) -> None:
    calls, routes = fake_api
    routes["/api/1/vehicles/42/vehicle_data"] = _FakeResponse(408, {})
    reading = asyncio.run(tc.read_vehicle(known_awake=True))
    assert reading.state == "asleep" and reading.sample is None
    assert calls == ["/api/1/vehicles", calls[1]] and "vehicle_data" in calls[1]

"""API smoke for the unit (HVAC) endpoints.

``GET /api/units`` flattens fetched devices (with the boost-delta rule
overlay); ``POST /api/units/{id}`` validates + forwards control payloads
(issue #247 clamping/validation). Cloud fetch/control is monkeypatched —
never the live MELCloud Home backend.
"""

from __future__ import annotations

from typing import List

import pytest
from fastapi.testclient import TestClient

from src.devices.hvac.melcloud_client import DeviceInfo


def test_units_route_runs_with_monkeypatched_cloud(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /api/units`` flattens the fetched devices — fetcher faked, no cloud."""
    fake = DeviceInfo(
        unit_id="unit-x",
        name="Fixture Office",
        building="Fixture",
        power=True,
        operation_mode="Cool",
        room_temperature=22.0,
        set_temperature=24.0,
        fan_speed="Auto",
        operation_modes=["Heat", "Cool"],
        fan_speeds=["Auto", "One"],
        temp_ranges={"Cool": (16.0, 31.0)},
    )

    async def fake_fetch_devices() -> List[DeviceInfo]:
        return [fake]

    monkeypatch.setattr(
        "app.webapp.routers.home.units.fetch_devices", fake_fetch_devices
    )

    resp = client.get("/api/units")
    assert resp.status_code == 200
    units = resp.json()["units"]
    assert len(units) == 1
    assert units[0]["unit_id"] == "unit-x"
    assert units[0]["operation_mode"] == "Cool"
    # temp_ranges tuples are serialised to lists for JSON.
    assert units[0]["temp_ranges"]["Cool"] == [16.0, 31.0]
    # A unit with no explicit connectivity flag defaults to reachable (#520).
    assert units[0]["reachable"] is True


def test_units_route_reports_unreachable_unit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``reachable=False`` reaches the PWA so it can dim/disable the card (#520)."""
    fake = DeviceInfo(
        unit_id="unit-offline",
        name="Fixture Offline",
        building="Fixture",
        power=True,
        operation_mode="Cool",
        room_temperature=22.0,
        set_temperature=24.0,
        fan_speed="Auto",
        reachable=False,
    )

    async def fake_fetch_devices() -> List[DeviceInfo]:
        return [fake]

    monkeypatch.setattr(
        "app.webapp.routers.home.units.fetch_devices", fake_fetch_devices
    )

    resp = client.get("/api/units")
    assert resp.status_code == 200
    assert resp.json()["units"][0]["reachable"] is False


@pytest.mark.parametrize(
    "operation_mode,cool_target,heat_target,expected_delta",
    [
        ("Cool", 27.0, None, -2.0),
        ("Heat", None, 21.0, 2.0),
    ],
)
def test_units_route_reports_signed_boost_delta(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    operation_mode: str,
    cool_target,
    heat_target,
    expected_delta: float,
) -> None:
    """``boost_delta_c`` is negative while cooling, positive while heating (#575).

    Reuses the same ``boosted_target()`` the automation engine applies, so the
    sign can never drift from what is actually being written to the unit.
    """
    from src.devices.hvac.hvac_automation import TempRule

    fake = DeviceInfo(
        unit_id="unit-boost",
        name="Fixture Boost",
        building="Fixture",
        power=True,
        operation_mode=operation_mode,
        room_temperature=22.0,
        set_temperature=24.0,
        fan_speed="Auto",
    )

    async def fake_fetch_devices() -> List[DeviceInfo]:
        return [fake]

    monkeypatch.setattr("app.webapp.routers.home.units.fetch_devices", fake_fetch_devices)
    monkeypatch.setattr(
        "app.webapp.routers.home.units.load_rules",
        lambda: {
            "unit-boost": TempRule(
                enabled=True,
                cool_target=cool_target,
                heat_target=heat_target,
                boost_enabled=True,
                boost_offset_c=2.0,
            )
        },
    )
    monkeypatch.setattr("app.webapp.routers.home.units.automation.get_boost_active", lambda _uid: True)

    resp = client.get("/api/units")
    assert resp.status_code == 200
    rule = resp.json()["units"][0]["temperature_rule"]
    assert rule["boost_active"] is True
    assert rule["boost_delta_c"] == expected_delta
    assert resp.json()["units"][0]["idle"] is False


def test_units_carry_the_engines_idle_flag(client: TestClient, monkeypatch) -> None:
    """A unit the engine reads as on but not running is marked ``idle`` for the PWA."""
    fake = DeviceInfo(unit_id="unit-idle", name="Unit", building="Home", power=True,
                      operation_mode="Heat", room_temperature=18.0, set_temperature=23.0,
                      fan_speed="Auto", actual_fan_speed="Off")

    async def fake_fetch_devices() -> List[DeviceInfo]:
        return [fake]

    monkeypatch.setattr("app.webapp.routers.home.units.fetch_devices", fake_fetch_devices)
    monkeypatch.setattr(
        "app.webapp.routers.home.units.automation.get_idle_flagged", lambda uid: uid == "unit-idle"
    )
    resp = client.get("/api/units")
    assert resp.status_code == 200
    assert resp.json()["units"][0]["idle"] is True


def test_schedule_routes_return_summary_and_entries_only(client: TestClient, monkeypatch) -> None:
    """GET and PUT answer with the summary and ``entries``; no flat single-schedule fields."""
    from src.devices.hvac.hvac_automation import ScheduleEntry

    entry = ScheduleEntry(id="s1", enabled=True, time="07:30", operation_mode="Heat",
                          set_temperature=21.0)
    monkeypatch.setattr("app.webapp.routers.home.units.load_schedules", lambda: {"u1": [entry]})
    monkeypatch.setattr("app.webapp.routers.home.units.set_schedules", lambda uid, entries: entries)

    got = client.get("/api/units/u1/schedule").json()
    put = client.put("/api/units/u1/schedule", json={"entries": [{"id": "s1", "time": "07:30"}]})

    assert put.status_code == 200
    for body in (got, put.json()):
        assert set(body) == {"enabled", "count", "next_time", "time", "entries"}
        assert body["entries"][0]["id"] == "s1"
    assert got["entries"][0]["set_temperature"] == 21.0


def test_schedule_route_round_trips_days(client: TestClient, tmp_path, monkeypatch) -> None:
    """Weekdays are stored cleaned; a payload without them means every day."""
    from src._schedule_store import DAYS
    from src.devices.hvac import hvac_automation

    monkeypatch.setattr(hvac_automation, "SCHEDULES_PATH", tmp_path / "hvac_schedules.json")

    put = client.put("/api/units/u1/schedule", json={"entries": [
        {"id": "s1", "time": "07:00", "days": ["Sat", "sun", "nonsense"]},
        {"id": "s2", "time": "08:00"},
    ]})

    assert put.status_code == 200
    for body in (put.json(), client.get("/api/units/u1/schedule").json()):
        assert [e["days"] for e in body["entries"]] == [["sat", "sun"], list(DAYS)]
    assert hvac_automation.load_schedules()["u1"][0].days == ["sat", "sun"]


def test_schedule_route_answers_with_a_late_one_off_switched_off(
    client: TestClient, tmp_path, monkeypatch
) -> None:
    """The PUT answers with the list as stored, so the editor sees the change."""
    from src.devices.hvac import hvac_automation

    monkeypatch.setattr(hvac_automation, "SCHEDULES_PATH", tmp_path / "hvac_schedules.json")

    put = client.put("/api/units/u1/schedule", json={"entries": [
        {"id": "past", "time": "07:00", "date": "2020-01-02"},
    ]}).json()

    assert [e["enabled"] for e in put["entries"]] == [False]
    assert put["count"] == 0


def test_schedule_route_serves_dates_and_next_runs(client: TestClient, tmp_path, monkeypatch) -> None:
    from src.devices.hvac import hvac_automation

    store = tmp_path / "hvac_schedules.json"
    monkeypatch.setattr(hvac_automation, "SCHEDULES_PATH", store)
    put = client.put("/api/units/u1/schedule", json={"entries": [
        {"id": "once", "time": "07:00", "date": "2099-01-02", "next_fire": "2000-01-01T00:00:00"},
        {"id": "past", "time": "7:30", "date": "2020-01-02"},
        {"id": "past", "time": "08:00", "enabled": "false"},
    ]})
    once, past, third = put.json()["entries"]
    assert once["date"] == "2099-01-02" and once["next_fire"].startswith("2099-01-02T07:00")
    assert past["time"] == "07:30" and past["next_fire"] is None
    assert third["id"] != "past" and third["enabled"] is False
    assert "next_fire" not in store.read_text(encoding="utf-8")
    assert put.json()["next_time"] == "07:00"


@pytest.mark.parametrize("entry", [{"time": "25:00"}, {"time": "soon"}, {"set_temperature": "hot"}])
def test_schedule_route_refuses_a_bad_value_and_keeps_the_stored_list(
    client: TestClient, tmp_path, monkeypatch, entry
) -> None:
    from src.devices.hvac import hvac_automation

    monkeypatch.setattr(hvac_automation, "SCHEDULES_PATH", tmp_path / "hvac_schedules.json")
    client.put("/api/units/u1/schedule", json={"entries": [{"id": "keep", "time": "07:00"}]})
    assert client.put("/api/units/u1/schedule", json={"entries": [entry]}).status_code == 400
    assert [e.id for e in hvac_automation.load_schedules()["u1"]] == ["keep"]


# ── Issue #247: control-unit input validation + temperature clamping ───


def test_control_unit_non_numeric_temperature_returns_422(
    client: TestClient,
) -> None:
    """A non-numeric ``set_temperature`` returns 422, not 502."""
    resp = client.post("/api/units/unit-x", json={"set_temperature": "hot"})
    assert resp.status_code == 422


def test_control_unit_invalid_operation_mode_returns_422(
    client: TestClient,
) -> None:
    """An unknown ``operation_mode`` string returns 422, not 502."""
    resp = client.post("/api/units/unit-x", json={"operation_mode": "Turbo"})
    assert resp.status_code == 422


def test_control_unit_invalid_fan_speed_returns_422(
    client: TestClient,
) -> None:
    """An unknown ``fan_speed`` string returns 422, not 502."""
    resp = client.post("/api/units/unit-x", json={"fan_speed": "Hurricane"})
    assert resp.status_code == 422


def test_control_unit_invalid_vane_vertical_returns_422(
    client: TestClient,
) -> None:
    """An unknown ``vane_vertical_direction`` string returns 422, not 502."""
    resp = client.post("/api/units/unit-x", json={"vane_vertical_direction": "Bad"})
    assert resp.status_code == 422


def test_control_unit_invalid_vane_horizontal_returns_422(
    client: TestClient,
) -> None:
    """An unknown ``vane_horizontal_direction`` string returns 422, not 502."""
    resp = client.post("/api/units/unit-x", json={"vane_horizontal_direction": "Bad"})
    assert resp.status_code == 422


def test_control_unit_valid_payload_calls_set_device_state(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid ``POST /api/units/{id}`` reaches ``set_device_state`` and returns 200."""
    calls: dict = {}
    fake_updated = DeviceInfo(
        unit_id="unit-x",
        name="Office",
        building="Fixture",
        power=True,
        operation_mode="Cool",
        room_temperature=22.0,
        set_temperature=24.0,
        fan_speed="Auto",
        operation_modes=["Heat", "Cool"],
        fan_speeds=["Auto", "One"],
        temp_ranges={"Cool": (16.0, 31.0)},
    )

    async def fake_set_device_state(unit_id: str, **kwargs) -> DeviceInfo:
        calls["unit_id"] = unit_id
        calls["kwargs"] = kwargs
        return fake_updated

    monkeypatch.setattr(
        "app.webapp.routers.home.units.set_device_state", fake_set_device_state
    )

    resp = client.post(
        "/api/units/unit-x",
        json={"power": True, "operation_mode": "Cool", "set_temperature": 24.0},
    )
    assert resp.status_code == 200
    assert calls["unit_id"] == "unit-x"
    assert calls["kwargs"] == {
        "power": True,
        "operation_mode": "Cool",
        "set_temperature": 24.0,
    }
    # Only the three sent fields are forwarded — omitted fields stay absent.
    assert "fan_speed" not in calls["kwargs"]


def test_control_unit_omitted_fields_not_forwarded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fields absent from the request body are not forwarded to ``set_device_state``."""
    calls: dict = {}
    fake_updated = DeviceInfo(
        unit_id="unit-x",
        name="Office",
        building="Fixture",
        power=False,
        operation_mode="Heat",
        room_temperature=20.0,
        set_temperature=21.0,
        fan_speed="Auto",
    )

    async def fake_set_device_state(unit_id: str, **kwargs) -> DeviceInfo:
        calls["kwargs"] = kwargs
        return fake_updated

    monkeypatch.setattr(
        "app.webapp.routers.home.units.set_device_state", fake_set_device_state
    )

    resp = client.post("/api/units/unit-x", json={"power": False})
    assert resp.status_code == 200
    # Only power was sent; no temperature / mode / fan / vane forwarded.
    assert calls["kwargs"] == {"power": False}


def test_control_unit_power_false_is_forwarded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``power: false`` (a falsy value) is forwarded, not treated as absent."""
    calls: dict = {}
    fake_updated = DeviceInfo(
        unit_id="unit-x",
        name="Office",
        building="Fixture",
        power=False,
        operation_mode=None,
        room_temperature=21.0,
        set_temperature=None,
        fan_speed=None,
    )

    async def fake_set_device_state(unit_id: str, **kwargs) -> DeviceInfo:
        calls["kwargs"] = kwargs
        return fake_updated

    monkeypatch.setattr(
        "app.webapp.routers.home.units.set_device_state", fake_set_device_state
    )

    resp = client.post("/api/units/unit-x", json={"power": False})
    assert resp.status_code == 200
    assert calls["kwargs"].get("power") is False


def test_a_setpoint_from_the_app_overrides_and_resume_ends_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control response carries the override; ``/resume`` ends it, twice harmlessly."""
    import app.webapp.automation as automation
    import app.webapp.manual_override as manual_override
    from src.devices.hvac.hvac_automation import TempRule

    async def fake_set_device_state(unit_id: str, **kwargs) -> DeviceInfo:
        return DeviceInfo(
            unit_id=unit_id, name="Office", building="Fixture", power=True,
            operation_mode="Heat", room_temperature=20.0,
            set_temperature=kwargs["set_temperature"], fan_speed="Auto",
        )

    monkeypatch.setattr("app.webapp.routers.home.units.set_device_state", fake_set_device_state)
    monkeypatch.setattr("app.webapp.routers.home.units.load_schedules", lambda: {})
    monkeypatch.setattr(manual_override, "load_rules", lambda: {"unit-x": TempRule(enabled=True)})
    monkeypatch.setattr(manual_override, "load_schedules", lambda: {})
    monkeypatch.setattr(automation, "_ENGINE_STATE", automation._EngineState())

    body = client.post("/api/units/unit-x", json={"set_temperature": 24.0}).json()
    assert body["override"]["source"] == "app" and body["override"]["until"] is None
    assert client.post("/api/units/unit-x/resume").json() == {"resumed": True, "override": None}
    assert client.post("/api/units/unit-x/resume").json() == {"resumed": False, "override": None}

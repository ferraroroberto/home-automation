"""The AC day plan over HTTP, with the outdoor temperature stubbed."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi.testclient import TestClient

from app.webapp.routers.hvac import day_plan as route
from src import telemetry
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.hvac_automation import ScheduleEntry, TempRule
from src.energy.solar.outdoor_temperature import OutdoorTemperatures
from src.local_time import HOME_TZ

_URL = "/api/hvac/day-plan"


@pytest.fixture(autouse=True)
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module, name, file in (
        (presets, "PRESETS_PATH", "hvac_presets.json"),
        (hvac, "RULES_PATH", "hvac_rules.json"),
        (hvac, "SCHEDULES_PATH", "hvac_schedules.json"),
        (hvac, "BOOST_CONFIG_PATH", "hvac_boost.json"),
    ):
        monkeypatch.setattr(module, name, tmp_path / file)
    telemetry.init_db()
    return tmp_path


def _today():
    return datetime.now(HOME_TZ).date()


@pytest.fixture
def outdoor(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Every day 10 °C, except the day before yesterday at 4 °C."""
    today = _today()
    hourly = {today + timedelta(days=d): [10.0] * 24 for d in range(-92, 8)}
    hourly[today - timedelta(days=2)] = [4.0] * 24
    holder: Dict[str, Optional[OutdoorTemperatures]] = {"value": OutdoorTemperatures(hourly, today)}

    async def fake(_today: Any = None) -> Optional[OutdoorTemperatures]:
        return holder["value"]

    monkeypatch.setattr(route, "fetch_outdoor_temperatures", fake)
    return holder


def _save(name: str, heat: float, on: str) -> str:
    settings = presets.AcSettings(
        rules={"u1": TempRule(enabled=True, heat_target=heat)},
        schedules={"u1": [ScheduleEntry(id="on", time=on, operation_mode="Heat"),
                          ScheduleEntry(id="off", time="22:00", power=False)]},
    )
    return presets.create_preset(name, settings).id


def _record(day, value: float) -> None:
    start = int(datetime(day.year, day.month, day.day, tzinfo=HOME_TZ).timestamp())
    with telemetry._connect() as conn:
        for hour in range(24):
            conn.execute(
                "INSERT INTO rollup_hourly (hour_start, domain, entity_id, metric, n, num_n, avg_num)"
                " VALUES (?, 'hvac', 'u1', 'room_temperature', 1, 1, ?)",
                (start + hour * 3600, value),
            )
        conn.commit()


def test_no_preset_answers_an_empty_plan(client: TestClient, outdoor: Dict) -> None:
    body = client.get(_URL).json()
    assert body["plans"] == [] and body["presets"] == []


def test_a_preset_and_a_comparison_for_one_day(client: TestClient, outdoor: Dict) -> None:
    first = _save("Winter v1", 20.0, "07:00")
    second = _save("Winter v2", 21.0, "06:30")
    day = _today() - timedelta(days=7)  # same day kind as both recorded days below
    _record(day - timedelta(days=7), 19.0)   # 10 °C outside, like the chosen day
    _record(_today() - timedelta(days=2), 15.0)  # 4 °C: only if it were the same day kind

    body = client.get(_URL, params={"date": day.isoformat(), "preset": first, "compare": second}).json()

    assert [p["name"] for p in body["plans"]] == ["Winter v1", "Winter v2"]
    v1, v2 = (p["units"]["u1"] for p in body["plans"])
    assert [(s["start"], s["power"], s["aim_c"]) for s in v1] == [(0, False, None), (420, True, 20.0), (1320, False, None)]
    assert v2[1]["start"] == 390 and v2[1]["aim_c"] == 21.0
    assert body["outdoor"]["available"] and body["outdoor"]["mean_c"] == 10.0
    assert body["expected"]["source"] == "recorded"
    assert body["expected"]["date"] == (day - timedelta(days=7)).isoformat()
    assert body["expected"]["rooms"]["u1"][12] == 19.0
    assert body["units"] == [{"unit_id": "u1", "name": None}]


def test_the_loaded_preset_is_the_default_and_bad_input_is_refused(
    client: TestClient, outdoor: Dict
) -> None:
    _save("Winter v1", 20.0, "07:00")
    loaded = _save("Winter v2", 21.0, "06:30")
    store = presets.load_store()
    presets.save_store(presets.PresetStore(store.presets, loaded))

    assert client.get(_URL).json()["plans"][0]["id"] == loaded
    assert client.get(_URL, params={"preset": "nope"}).status_code == 404
    assert client.get(_URL, params={"date": "tomorrow"}).status_code == 400
    too_far = (_today() + timedelta(days=30)).isoformat()
    assert client.get(_URL, params={"date": too_far}).status_code == 400


def test_without_outdoor_or_recordings_the_plan_still_draws(
    client: TestClient, outdoor: Dict
) -> None:
    _save("Winter v1", 20.0, "07:00")
    outdoor["value"] = None

    body = client.get(_URL).json()

    assert body["outdoor"] == {"available": False, "hourly": None, "mean_c": None, "forecast": False}
    assert body["expected"]["date"] is None
    assert body["plans"][0]["units"]["u1"][1]["aim_c"] == 20.0


def test_a_draft_is_planned_without_writing_anything(
    client: TestClient, outdoor: Dict, stores: Path
) -> None:
    preset_id = _save("Winter v1", 20.0, "07:00")
    before = {f.name: f.read_bytes() for f in stores.iterdir() if f.suffix == ".json"}
    draft = client.get(f"/api/hvac/presets/{preset_id}").json()
    draft["schedules"]["u1"][0]["time"] = "06:15"
    draft["rules"]["u1"]["heat_target"] = 21.5
    day = _today().isoformat()

    body = client.post(_URL + "/draft", json={"date": day, "settings": draft}).json()

    segments = body["units"]["u1"]
    assert [(s["start"], s["power"], s["aim_c"]) for s in segments] == [
        (0, False, None), (375, True, 21.5), (1320, False, None)]
    assert [(p["entry_id"], p["minute"], p["aim_field"]) for p in body["points"]["u1"]] == [
        ("on", 375, "heat_target"), ("off", 1320, None)]
    after = {f.name: f.read_bytes() for f in stores.iterdir() if f.suffix == ".json"}
    assert after == before
    assert presets.load_store().get(preset_id).settings.schedules["u1"][0].time == "07:00"


def test_a_bad_draft_is_refused_with_the_field_named(client: TestClient, outdoor: Dict) -> None:
    preset_id = _save("Winter v1", 20.0, "07:00")
    draft = client.get(f"/api/hvac/presets/{preset_id}").json()
    draft["schedules"]["u1"][0]["time"] = "25:99"

    reply = client.post(_URL + "/draft", json={"settings": draft})

    assert reply.status_code == 400
    assert "schedules.u1[0].time" in reply.json()["detail"]

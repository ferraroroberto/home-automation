"""The thermal model, over an invented two-room house whose true behaviour the test sets itself."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src import telemetry
from src.energy.house_thermal import __main__ as cli
from src.energy.house_thermal import fit as fitting
from src.energy.house_thermal.assumptions import described, values
from src.energy.house_thermal.network import LOSS_PATHS, build_network
from src.energy.house_thermal.page import ENGINE, render_page
from src.energy.house_thermal.recordings import (
    HOUR_S,
    Recordings,
    RecordingsError,
    read_recordings,
)
from src.energy.house_thermal.report import REFERENCE_H, build_report
from src.energy.house_thermal.settings import SettingsError, Unit, load_settings
from src.energy.house_thermal.simulate import assemble, run
from src.energy.house_thermal.weather import (
    Weather,
    WeatherError,
    ac_efficiency,
    boundary_temperatures,
    parse_hours,
    weather_for,
)
from src.location_config import LocationConfig
from src.no_window import NO_WINDOW

START = 1_700_000_000 // HOUR_S * HOUR_S
UNITS = (Unit("u1", "west", "m:1", 1500.0), Unit("u2", "east", "m:2", 1500.0))


def _room(room_id: str, faces: list[str], window_m2: float) -> dict[str, Any]:
    """A 4 x 5 m room, 2.5 m high, with a window in its south wall."""
    sizes = [(4, 180), (5, 90), (4, 0), (5, 270)]
    return {
        "id": room_id, "name": room_id.title(), "level": "ground", "kind": "room", "area_m2": 20.0, "volume_m3": 50.0,
        "above": {"roof": 1.0}, "below": {"ground": 1.0},
        "walls": [{"length_m": length, "area_m2": length * 2.5, "azimuth_deg": azimuth,
                   "faces": [{"level": "ground", "to": to, "length_m": length}]} for (length, azimuth), to in zip(sizes, faces)],
        "openings": [{"id": f"{room_id}_w", "kind": "window", "to": "outside", "wall": 0, "azimuth_deg": 180, "area_m2": window_m2}],
    }


@pytest.fixture(scope="module")
def geometry() -> dict[str, Any]:
    west = _room("west", ["outside", "east", "outside", "neighbour"], 2.0)
    west["openings"].append({"id": "d", "kind": "door", "to": "east", "wall": 1, "azimuth_deg": 90, "area_m2": 1.6})
    return {"rooms": [west, _room("east", ["outside", "outside", "outside", "west"], 5.0)]}


def _weather(count: int) -> Weather:
    hours = START + np.arange(count) * HOUR_S
    clock = np.arange(count) % 24
    rng = np.random.default_rng(3)
    drift = np.repeat(rng.normal(0, 3, count // 24 + 1), 24)[:count]
    sun = np.clip(np.sin((clock - 7) / 10 * np.pi), 0, None) * (clock < 17)
    return Weather(hours, 9 + drift + 4 * np.sin((clock - 9) / 24 * 2 * np.pi), np.full(count, 14.0), 500 * sun, 80 * sun,
                   300 * sun, 90 + 18.0 * (clock - 7), 30 * sun - 1)


def _problem(geometry: dict[str, Any], count: int) -> fitting.Problem:
    assumed = values({})
    weather = _weather(count)
    clock = np.arange(count) % 24
    running = np.column_stack([(clock >= 9) & (clock < 20), (clock >= 14) & (clock < 22)]).astype(float)
    recordings = Recordings(weather.hours, np.full((count, 2), 18.0), running, running * [250.0, 180.0], np.zeros(2))
    return fitting.Problem(build_network(geometry, assumed), ["west", "east"], recordings, weather,
                           boundary_temperatures(weather, assumed["neighbour_c"]), ac_efficiency(weather.outdoor, assumed))


@pytest.fixture(scope="module")
def fitted(geometry: dict[str, Any]) -> tuple[fitting.Fit, np.ndarray]:
    """A fit to temperatures the model itself made with known unknowns, plus a sensor's noise."""
    problem = _problem(geometry, 9 * 7 * 24)
    names = fitting.parameter_names(problem.sensed)
    truth = np.zeros(len(names))
    truth[names.index("west:loss")] = -1.5
    truth[names.index("east:loss")] = 1.5
    _, reading = fitting.simulate(problem, names, truth[None])
    noise = np.random.default_rng(5).normal(0, 0.2, reading[:, 0].shape)
    problem.recordings.temperature[:] = reading[:, 0] + noise
    return fitting.fit(problem), truth


def test_conductances_follow_the_areas(geometry: dict[str, Any]) -> None:
    network = build_network(geometry, values({}))

    def total(room: str, path: str) -> float:
        return sum(link["ua"] for link in network["links"] if link["room"] == room and link["path"] == path)

    assert total("west", "window") == pytest.approx(2.0 * 3.3)
    assert total("west", "wall") == pytest.approx((2 * 10 - 2.0) * 0.8)
    assert total("west", "roof") == pytest.approx(20 * 0.8)
    assert total("west", "party") == pytest.approx(12.5 * 1.2)
    # Both rooms list the wall between them; it must count once.
    assert sum(link["ua"] for link in network["links"] if link["path"] == "partition") == pytest.approx(12.5 * 2.1)
    assert sum(link["ua"] for link in network["links"] if link["path"] == "door") == pytest.approx(1.6 * 25)


def test_a_room_without_a_height_is_refused(geometry: dict[str, Any]) -> None:
    west, east = geometry["rooms"]
    with pytest.raises(ValueError, match="No ceiling height for east"):
        build_network({"rooms": [west, {**east, "volume_m3": None}]}, values({}))


def test_steady_heat_leaves_as_fast_as_it_enters(geometry: dict[str, Any]) -> None:
    network = build_network(geometry, values({}))
    count = len(network["nodes"])
    heat = np.zeros((1, count))
    heat[0, network["nodes"].index("west.air")] = 1000.0
    system = assemble(network, np.ones((1, len(network["links"]))), np.ones((1, count)))
    end = run(system, np.full(count, 10.0), np.full((60000, 3), 10.0), lambda _: heat)[-1, 0]
    at = dict(zip(network["nodes"], end))
    out = sum(link["ua"] * (at[link["a"]] - 10.0) for link in network["links"] if link["b"] in ("outdoor", "ground", "neighbour"))
    assert out == pytest.approx(1000.0, rel=1e-3)
    assert at["west.air"] > at["east.air"] > 10.0


def test_the_fit_finds_which_room_leaks_and_forecasts_the_weeks_kept_out(fitted: tuple[fitting.Fit, np.ndarray]) -> None:
    result, truth = fitted
    found = dict(zip(result.names, result.x))
    assert found["west:loss"] < -0.5 and found["east:loss"] > 0.5
    rows = {row["room"]: row for row in fitting.accuracy(result)}
    assert all(row["held_out_rmse_c"] < 0.35 for row in rows.values())
    assert all(row["held_out_rmse_c"] < row["yesterday_rmse_c"] for row in rows.values())
    assert rows["west"]["held_out_days"] == 14


def test_weeks_kept_out_never_reach_the_fit(fitted: tuple[fitting.Fit, np.ndarray]) -> None:
    result, _ = fitted
    changed = result.problem.recordings.temperature.copy()
    changed[result.held_out] += 5.0
    problem = replace(result.problem, recordings=replace(result.problem.recordings, temperature=changed))
    assert fitting.fit(problem).x == pytest.approx(result.x, abs=1e-6)


def test_one_week_in_four_is_kept_out_the_newest_included() -> None:
    weeks = fitting.held_out_hours(9 * 168).reshape(9, 168)
    # The first week would be next in line, but the run starts from it.
    assert weeks.all(axis=1).tolist() == [False, False, False, False, True, False, False, False, True]
    assert not weeks[0].any()


def test_report_ranks_by_loss_and_its_paths_add_up(fitted: tuple[fitting.Fit, np.ndarray]) -> None:
    report = build_report(fitted[0], UNITS)
    assert [room["id"] for room in report["rooms"]] == ["east", "west"]
    for room in report["rooms"]:
        assert set(room["paths_w"]) == set(LOSS_PATHS)
        assert sum(room["paths_w"].values()) == pytest.approx(room["loss_w"], abs=3)
        assert room["loss_low_w"] <= room["loss_w"] <= room["loss_high_w"]
        assert room["pace"]["warm_up_h"] is None or room["pace"]["warm_up_h"] > 0
    units = {unit["room"]: unit for unit in report["what_if"]["units"]}
    assert sum(units["west"]["on"]) == 11 and sum(units["east"]["on"]) == 8
    assert units["west"]["metered_kwh_day"] == pytest.approx(2.75)


_NODE_RUN = """
const { readFileSync } = require("fs");
const { engine, model, change } = JSON.parse(readFileSync(0, "utf8"));
const { simulateHouse, summarize } = new Function(engine + "; return { simulateHouse, summarize };")();
const off = model.units.map((u) => ({ ...u, on: u.on.map(() => false) }));
const always = model.units.map((u) => ({ ...u, on: u.on.map(() => true), max_heat_w: 1e6, target_c: 20, sensor_offset_c: 0.5 }));
const total = (scale) => summarize(model, model.units, simulateHouse(model, model.units, scale), 18).reduce((s, r) => s + r.kwhPerDay, 0);
console.log(JSON.stringify({
  off: simulateHouse(model, off, () => 1).temperatures, held: simulateHouse(model, always, () => 1).temperatures.at(-1),
  asIs: total(() => 1), better: total((link) => (link.path === "window" ? change : 1)),
}));
"""


def test_the_page_runs_the_same_model(fitted: tuple[fitting.Fit, np.ndarray]) -> None:
    node = shutil.which("node")
    assert node, "node is a prerequisite of this repo's gate"
    result = fitted[0]
    model = build_report(result, UNITS)["what_if"]
    sent = json.dumps({"engine": ENGINE.read_text(encoding="utf-8"), "model": model, "change": 0.3})
    done = subprocess.run([node, "-e", _NODE_RUN], input=sent, capture_output=True, text=True, encoding="utf-8", timeout=60,
                          creationflags=NO_WINDOW, check=True)
    page = json.loads(done.stdout)
    problem = result.problem
    links, capacities = fitting.scales(problem.network, problem.sensed, fitting.factors(result.names, result.x[None]))
    heat = np.zeros((REFERENCE_H, 1, len(model["nodes"])))
    for name, series in model["heat"].items():
        heat[:, 0, model["nodes"].index(name)] = series
    here = run(assemble(problem.network, links, capacities), np.array(model["start"]), np.array(model["outside"]), lambda h: heat[h])
    assert np.array(page["off"]) == pytest.approx(here[:, 0], abs=0.02)
    # A thermostat with heat to spare holds its target, less the sensor's own error.
    assert [page["held"][model["nodes"].index(f"{room}.air")] for room in ("west", "east")] == pytest.approx([19.5, 19.5], abs=0.01)
    assert page["better"] < page["asIs"]


def _store(db: Path, circuit: list[float], states: list[str], mode: str = "Heat", temperature: float = 18.0) -> None:
    telemetry.init_db(db)
    rows = []
    for i, (drawn, state) in enumerate(zip(circuit, states)):
        hour = START + i * HOUR_S
        rows += [(hour, "circuit", "m:1", "power_w", drawn, None)]
        for unit in ("u1", "u2"):
            rows += [(hour, "hvac", unit, "room_temperature", temperature, None), (hour, "hvac", unit, "set_temperature", 20.0, None),
                     (hour, "hvac", unit, "power", None, state if unit == "u1" else "off"), (hour, "hvac", unit, "operation_mode", None, mode)]
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO rollup_hourly (hour_start, domain, entity_id, metric, n, num_n, avg_num, txt_last)"
                         " VALUES (?, ?, ?, ?, 1, 1, ?, ?)", rows)


SHARED = (Unit("u1", "west", "m:1", 500.0), Unit("u2", "east", "m:1", 500.0))


def test_other_loads_on_the_circuit_are_taken_off(tmp_path: Path) -> None:
    db = tmp_path / "t.sqlite3"
    # The fifth hour holds an oven: more than the unit can draw.
    _store(db, [100, 100, 400, 400, 2600, 100], ["off", "off", "on", "on", "on", "off"])
    got = read_recordings(SHARED, START, START + 6 * HOUR_S, db)
    assert got.running[:, 0].tolist() == [0, 0, 0.5, 1, 1, 0.5]
    assert got.power_w[3, 0] == pytest.approx(300)
    assert got.power_w[4, 0] < 500 and got.replaced[0] > 0
    assert not got.power_w[:, 1].any()


def test_cooling_takes_heat_out(tmp_path: Path) -> None:
    db = tmp_path / "t.sqlite3"
    _store(db, [100, 400, 400], ["off", "on", "on"], mode="Cool")
    assert read_recordings(SHARED, START, START + 3 * HOUR_S, db).power_w[2, 0] == pytest.approx(-300)


def test_missing_recordings_are_named(tmp_path: Path) -> None:
    db = tmp_path / "t.sqlite3"
    _store(db, [100, 400], ["on", "on"])
    with pytest.raises(RecordingsError, match="no hour with its AC units off"):
        read_recordings(SHARED, START, START + 2 * HOUR_S, db)
    with pytest.raises(RecordingsError, match="Nothing recorded for attic, m:9"):
        read_recordings((*SHARED, Unit("u3", "attic", "m:9", 1.0)), START, START + 2 * HOUR_S, db)


def test_weather_hours_and_gaps() -> None:
    known = parse_hours({"hourly": {
        "time": ["2026-01-01T12:00", "2026-01-01T13:00"], "temperature_2m": [5.0, 6.0], "direct_normal_irradiance": [100.0, 400.0],
        "diffuse_radiation": [50.0, 60.0], "shortwave_radiation": [90.0, 300.0], "soil_temperature_54cm": [10.0, 12.0]}})
    noon = min(int(key) for key in known)
    place = LocationConfig(lat=40.0, lon=0.0)
    got = weather_for(known, np.array([noon]), place)
    # The sun of 12:00 to 13:00 is stamped 13:00.
    assert (got.outdoor[0], got.direct[0]) == (5.0, 400.0)
    south, north = got.on_surface(180)[0], got.on_surface(0)[0]
    assert south > 300 > north == pytest.approx(0.5 * 60 + 0.1 * 300)
    with pytest.raises(WeatherError, match="No weather for 1 of 2 hours"):
        weather_for(known, np.array([noon - HOUR_S, noon]), place)


@pytest.mark.parametrize(("change", "message"), [
    ({"schema_version": 9}, "schema_version 9"),
    ({"units": []}, "lists no units"),
    ({"units": [{"unit_id": "u", "room": "attic", "circuit": "m:1", "max_w": 1}]}, "no such room: attic"),
    ({"units": [{"unit_id": "u", "room": "west", "circuit": "m:1", "max_w": 1}] * 2}, "two units in one room"),
    ({"units": [{"unit_id": "u", "room": "west", "max_w": 1}]}, "lacks 'circuit'"),
])
def test_a_wrong_settings_file_is_explained(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    good = {"schema_version": 1, "fit_from": "2026-01-01", "units": [{"unit_id": "u", "room": "west", "circuit": "m:1", "max_w": 1}]}
    path = tmp_path / "thermal.json"
    path.write_text(json.dumps(good), encoding="utf-8")
    assert load_settings(path, {"west"}).units[0].room == "west"
    path.write_text(json.dumps({**good, **change}), encoding="utf-8")
    with pytest.raises(SettingsError, match=message):
        load_settings(path, {"west"})


def test_an_assumption_can_be_replaced() -> None:
    assumed = values({"u_window": 1.4})
    assert next(row for row in described(assumed) if row["key"] == "u_window")["basis"] == "Set in the settings file"
    with pytest.raises(ValueError, match="Unknown assumption: u_widnow"):
        values({"u_widnow": 1.0})


def test_results_are_never_written_where_git_sees_them(tmp_path: Path) -> None:
    repo = Path(cli.__file__).resolve().parents[3]
    assert cli.main(["--folder", str(repo / "docs")]) == 2
    assert cli.main(["--folder", str(tmp_path)]) == 2  # no geometry there


def test_a_room_name_cannot_close_the_script() -> None:
    page = render_page({"rooms": [{"name": "</script><b>"}]})
    assert "</script><b>" not in page and "simulateHouse" in page and "__HOUSE_THERMAL__" not in page

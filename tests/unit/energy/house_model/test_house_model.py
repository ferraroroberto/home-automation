"""The house model, over an invented two-floor house and a scan made from it."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from src.energy.house_model import __main__ as cli
from src.energy.house_model.build import build_geometry
from src.energy.house_model.capture import (
    CaptureError,
    read_point_cloud,
    read_room_areas,
)
from src.energy.house_model.plan import PlanError, check_plan
from src.energy.house_model.polygons import outward_azimuth, signed_area, triangulate
from src.energy.house_model.view import render_view

WEST = [[0, 0], [4, 0], [4, 5], [0, 5]]
EAST = [[4.1, 0], [7.1, 0], [7.1, 5], [5.6, 5], [5.6, 3], [4.1, 3]]
LOFT = [[0, 0], [4, 0], [4, 5], [0, 5]]


def _room(room_id: str, level: str, polygon: list, dimensions: list, search: list) -> dict[str, Any]:
    return {"id": room_id, "name": room_id, "level": level, "polygon": polygon, "plan_dimensions_m": dimensions,
            "ceiling_search_m": search, "scan_rooms": [room_id.title()]}


@pytest.fixture
def plan() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "page_up_azimuth_deg": 0,
        "scan_floor_z_m": -1.4,
        "levels": [
            {"id": "ground", "name": "Ground", "elevation_m": 0, "wall_slice_m": [1.0, 2.0]},
            {"id": "upper", "name": "Upper", "elevation_m": 3.0, "wall_slice_m": [0.6, 1.6]},
        ],
        "rooms": [
            _room("west", "ground", WEST, [[4, 5]], [1.9, 2.8]),
            _room("east", "ground", EAST, [[3, 5], [-1.5, 2]], [1.9, 2.8]),
            _room("loft", "upper", LOFT, [[4, 5]], [1.7, 4.5]),
        ],
        "party_walls": [[-0.5, -0.5, 0, 5.5]],
        "openings": [
            {"id": "w1", "kind": "window", "room": "west", "start": [1, 0], "end": [2.5, 0], "bottom_m": 1,
             "height_m": 1.2, "source": "plan"},
            {"id": "w2", "kind": "window", "room": "east", "shape": "round", "start": [7.1, 1], "end": [7.1, 2],
             "bottom_m": 1, "height_m": 1, "source": "scan"},
        ],
        "heat_sources": [
            {"id": "ac", "kind": "ac_indoor", "room": "loft", "start": [1, 5], "end": [1.8, 5], "bottom_m": 2.2,
             "height_m": 0.3, "source": "scan"},
        ],
        "expected_counts": {"window": 2, "ac_indoor": 1},
    }


def _scan() -> np.ndarray:
    """Points on the floors, walls and ceilings, turned 4 degrees and moved off the plan's origin."""
    rng = np.random.default_rng(1)
    parts = []
    for x0, y0, x1, y1, floor, top in ((0, 0, 4, 5, -1.4, None), (4.1, 0, 7.1, 5, -1.4, None), (0, 0, 4, 5, 1.6, "slope")):
        xy = rng.uniform([x0, y0], [x1, y1], (12000, 2))
        if x0 > 4:
            xy = xy[(xy[:, 0] > 5.6) | (xy[:, 1] < 3)]
        ceiling = 2.6 if top is None else 2.0 + 0.4 * xy[:, 1]
        parts += [np.c_[xy, np.full(len(xy), floor)], np.c_[xy, floor + ceiling * np.ones(len(xy))]]
    for polygon, floor in ((WEST, -1.4), (EAST, -1.4), (LOFT, 1.6)):
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            t = rng.random((4000, 1))
            parts.append(np.c_[np.array(a) + t * (np.array(b) - np.array(a)), floor + rng.random(4000) * 2.0])
    points = np.concatenate(parts)
    turn = np.radians(4)
    spin = np.array([[np.cos(turn), -np.sin(turn)], [np.sin(turn), np.cos(turn)]])
    points[:, :2] = points[:, :2] @ spin.T + [-6.0, 2.5]
    return points


def _write_ply(path: Path, points: np.ndarray, kind: str = "binary_little_endian") -> Path:
    header = (f"ply\nformat {kind} 1.0\nelement vertex {len(points)}\nproperty double x\nproperty double y\n"
              "property double z\nproperty uchar red\nend_header\n")
    table = np.zeros(len(points), dtype=[("p", "<f8", 3), ("red", "u1")])
    table["p"] = points
    path.write_bytes(header.encode() + table.tobytes())
    return path


def _by_id(geometry: dict[str, Any]) -> dict[str, Any]:
    return {room["id"]: room for room in geometry["rooms"]}


def _result(geometry: dict[str, Any], start: str) -> str:
    return next(c["result"] for c in geometry["checks"] if c["check"].startswith(start))


def test_scan_gives_heights_in_the_plans_coordinates(plan: dict[str, Any]) -> None:
    geometry = build_geometry(plan, _scan(), {"West": 19.4})
    rooms = _by_id(geometry)
    assert rooms["west"]["ceiling"]["shape"] == "flat"
    assert rooms["west"]["ceiling"]["mean_m"] == pytest.approx(2.6, abs=0.03)
    assert rooms["east"]["volume_m3"] == pytest.approx(12 * 2.6, abs=0.5)
    assert rooms["loft"]["floor_m"] == pytest.approx(3.0, abs=0.02)
    assert rooms["loft"]["ceiling"]["shape"] == "sloped"
    south, north = rooms["loft"]["walls"][0], rooms["loft"]["walls"][2]
    assert np.mean(north["heights_m"]) - np.mean(south["heights_m"]) == pytest.approx(1.8, abs=0.2)
    assert rooms["west"]["scan_area_m2"] == 19.4
    assert {check["result"] for check in geometry["checks"]} == {"pass"}


def test_walls_say_what_they_face(plan: dict[str, Any]) -> None:
    rooms = _by_id(build_geometry(plan))
    faces = {wall["azimuth_deg"]: {f["to"]: f["length_m"] for f in wall["faces"]} for wall in rooms["west"]["walls"]}
    assert faces[180] == {"outside": 4.0}
    assert faces[90] == {"east": 3.0, "outside": 2.0}
    assert faces[270] == {"neighbour": 5.0}
    assert rooms["west"]["above"] == {"loft": 1.0}
    assert rooms["loft"]["above"] == {"roof": 1.0}
    assert rooms["east"]["above"] == {"no_room_above": 1.0}


def test_the_end_of_a_dividing_wall_is_not_outdoors(plan: dict[str, Any]) -> None:
    south = {**_room("south", "ground", [[0, -3.1], [7.1, -3.1], [7.1, -0.1], [0, -0.1]], [[7.1, 3]], [1.9, 2.8])}
    plan["rooms"].append(south)
    north_wall = next(w for w in _by_id(build_geometry(plan))["south"]["walls"] if w["azimuth_deg"] == 0)
    assert {face["to"] for face in north_wall["faces"]} == {"west", "east"}


def test_opening_areas_and_directions(plan: dict[str, Any]) -> None:
    rooms = _by_id(build_geometry(plan))
    window, porthole = rooms["west"]["openings"][0], rooms["east"]["openings"][0]
    assert (window["area_m2"], window["azimuth_deg"], window["glazing"]) == (1.8, 180, "unknown")
    assert (porthole["area_m2"], porthole["azimuth_deg"]) == (0.79, 90)


def test_without_a_scan_heights_are_unknown_not_passed(plan: dict[str, Any]) -> None:
    geometry = build_geometry(plan)
    assert _by_id(geometry)["west"]["volume_m3"] is None
    assert _result(geometry, "Ceiling height") == "unknown"


def test_checks_report_a_wrong_area_a_missing_window_and_an_unseen_unit(plan: dict[str, Any]) -> None:
    plan["rooms"][0]["plan_dimensions_m"] = [[4, 5.4]]
    plan["openings"].pop()
    plan["heat_sources"][0]["position"] = "not_seen"
    geometry = build_geometry(plan)
    assert _result(geometry, "Room areas") == "fail"
    assert _result(geometry, "Every window") == "fail"
    assert _result(geometry, "Every heat source") == "unknown"


def test_a_scan_of_another_house_is_refused(plan: dict[str, Any]) -> None:
    rng = np.random.default_rng(2)
    clutter = np.c_[rng.uniform(-1, 1, (20000, 2)), rng.uniform(-1.5, 5, 20000)]
    with pytest.raises(CaptureError, match="walls match the scan"):
        build_geometry(plan, clutter)


def test_plan_problems_name_the_entry(plan: dict[str, Any]) -> None:
    broken = copy.deepcopy(plan)
    broken["openings"][0]["start"] = [1, 2]
    del broken["heat_sources"][0]["source"]
    with pytest.raises(PlanError) as err:
        check_plan(broken)
    assert "window w1 is" in str(err.value) and "ac_indoor ac does not say" in str(err.value)


def test_point_cloud_round_trip_and_refusals(tmp_path: Path) -> None:
    points = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]])
    assert np.array_equal(read_point_cloud(_write_ply(tmp_path / "a.ply", points)), points)
    with pytest.raises(CaptureError, match="binary"):
        read_point_cloud(_write_ply(tmp_path / "b.ply", points, "ascii"))
    short = tmp_path / "c.ply"
    short.write_bytes((tmp_path / "a.ply").read_bytes()[:-5])
    with pytest.raises(CaptureError, match="cut short"):
        read_point_cloud(short)


def test_room_areas_come_from_the_floor_area_rows(tmp_path: Path) -> None:
    table = tmp_path / "rooms.csv"
    table.write_text("Floor,Room,Description,Value\nFloor 1,Kitchen,Floor area [m^2],19.0\n"
                     "Floor 1,Kitchen,Wall area [m^2],49.9\n", encoding="utf-8")
    assert read_room_areas(table) == {"Kitchen": 19.0}


def test_polygon_helpers() -> None:
    assert sum(signed_area(t) for t in triangulate(EAST)) == pytest.approx(12)
    assert outward_azimuth((0, 0), (1, 0), 13.3) == pytest.approx(193.3)


def test_view_holds_the_data_and_cannot_be_broken_out_of(plan: dict[str, Any]) -> None:
    plan["rooms"][0]["name"] = "</script><b>"
    page = render_view(build_geometry(plan))
    assert "__HOUSE_GEOMETRY__" not in page and "</script><b>" not in page
    assert page.count("</script>") == 1 and "http" not in page


def test_command_writes_both_files_and_refuses_a_tracked_folder(plan: dict[str, Any], tmp_path: Path) -> None:
    source = tmp_path / "plan.json"
    source.write_text(json.dumps(plan), encoding="utf-8")
    cloud = _write_ply(tmp_path / "scan.ply", _scan())
    assert cli.main(["--plan", str(source), "--cloud", str(cloud)]) == 0
    assert json.loads((tmp_path / "house_geometry.json").read_text(encoding="utf-8"))["schema_version"] == 1
    assert (tmp_path / "house_view.html").exists()
    assert cli.main(["--plan", str(source), "--out", str(Path(cli.__file__).parent)]) == 2
    assert cli.main(["--plan", str(tmp_path / "none.json")]) == 2

"""Turn the plan and the scan into the room geometry file the thermal model reads."""

from __future__ import annotations

import logging
import math
from collections import Counter
from itertools import groupby
from typing import Any, Optional

import numpy as np

from src.energy.house_model.capture import (
    CaptureError,
    CeilingCells,
    Placement,
    ceiling_cells,
    floor_height,
    place_floor,
)
from src.energy.house_model.plan import wall_index
from src.energy.house_model.polygons import (
    Point,
    counter_clockwise,
    edges,
    inside,
    outward_azimuth,
    signed_area,
)

logger = logging.getLogger(__name__)

GEOMETRY_SCHEMA_VERSION = 1
AREA_TOLERANCE = 0.05
# Below this share of plan walls landing on scan walls, the floor was fitted to the wrong place.
_MIN_WALL_MATCH = 0.5
# A neighbouring room starts within the thickness of the wall between them.
_WALL_REACH_M = (0.08, 0.2, 0.35)
_STEP_M = 0.1
# A shorter stretch between two rooms is the end of a dividing wall, not a surface facing outdoors.
_WALL_END_M = 0.32
_GLAZED = ("window", "glass_door", "skylight")


def build_geometry(
    plan: dict[str, Any], cloud: Optional[np.ndarray] = None, scan_areas: Optional[dict[str, float]] = None
) -> dict[str, Any]:
    """The geometry file's content: every room with its walls, openings and heat sources.

    Without a cloud every height is ``None`` and the heights check reads ``unknown``.
    """
    rings = {room["id"]: counter_clockwise(room["polygon"]) for room in plan["rooms"]}
    measured, placements = _measure_heights(plan, rings, cloud)
    rooms = [_room(room, plan, rings, measured.get(room["id"]), scan_areas or {}) for room in plan["rooms"]]
    return {
        "schema_version": GEOMETRY_SCHEMA_VERSION,
        "units": "metres; x to the plan's right, y up the page; azimuths clockwise from true north",
        "page_up_azimuth_deg": plan["page_up_azimuth_deg"],
        "levels": plan["levels"],
        "scan_fit": {
            level: {"turn_deg": p.turn_deg, "wall_match": round(p.wall_match, 3)} for level, p in placements.items()
        },
        "rooms": rooms,
        "checks": _checks(plan, rooms),
        "open_points": plan.get("open_points", []),
    }


def _measure_heights(
    plan: dict[str, Any], rings: dict[str, list[Point]], cloud: Optional[np.ndarray]
) -> tuple[dict[str, tuple[float, CeilingCells]], dict[str, Placement]]:
    measured: dict[str, tuple[float, CeilingCells]] = {}
    placements: dict[str, Placement] = {}
    if cloud is None:
        return measured, placements
    if "scan_floor_z_m" not in plan:
        raise CaptureError("The plan has no scan_floor_z_m, the scan height of the reference floor.")
    for level in plan["levels"]:
        base = plan["scan_floor_z_m"] + level["elevation_m"]
        rooms = [room for room in plan["rooms"] if room["level"] == level["id"]]
        low, high = level["wall_slice_m"]
        placement = place_floor(cloud, [rings[room["id"]] for room in rooms], (base + low, base + high))
        if placement.wall_match < _MIN_WALL_MATCH:
            raise CaptureError(
                f"Only {placement.wall_match:.0%} of the {level['id']} floor's walls match the scan; "
                "check the plan's corners and scan_floor_z_m."
            )
        placements[level["id"]] = placement
        logger.info("ℹ️ %s floor fitted: %.0f%% of its walls match the scan", level["id"], placement.wall_match * 100)
        points = np.column_stack([placement.to_plan(cloud[:, :2]), cloud[:, 2]])
        for room in rooms:
            if "ceiling_search_m" not in room:
                continue
            in_room = points[inside(points[:, :2], rings[room["id"]])]
            floor = floor_height(in_room[:, 2], base + room.get("floor_offset_m", 0.0))
            try:
                cells = ceiling_cells(in_room, rings[room["id"]], floor, tuple(room["ceiling_search_m"]))
            except CaptureError as err:
                raise CaptureError(f"{room['id']}: {err}") from err
            measured[room["id"]] = (floor - plan["scan_floor_z_m"], cells)
    return measured, placements


def _room(
    room: dict[str, Any], plan: dict[str, Any], rings: dict[str, list[Point]],
    measured: Optional[tuple[float, CeilingCells]], scan_areas: dict[str, float],
) -> dict[str, Any]:
    ring = rings[room["id"]]
    area = signed_area(ring)
    level = next(level for level in plan["levels"] if level["id"] == room["level"])
    floor_m, cells = measured or (level["elevation_m"] + room.get("floor_offset_m", 0.0), None)
    mean = _ceiling(cells)["mean_m"]
    plan_area = sum(math.copysign(w * d, w) for w, d in room["plan_dimensions_m"])
    scanned = [scan_areas[name] for name in room.get("scan_rooms", []) if name in scan_areas]
    return {
        "id": room["id"],
        "name": room["name"],
        "level": room["level"],
        "kind": room.get("kind", "room"),
        "floor_polygon": [list(corner) for corner in ring],
        "floor_m": round(floor_m, 2),
        "area_m2": round(area, 2),
        "plan_area_m2": round(plan_area, 2),
        "scan_area_m2": round(sum(scanned), 2) if scanned else None,
        "ceiling": _ceiling(cells),
        "volume_m3": None if mean is None else round(area * mean, 1),
        "below": _overlaps(room, plan, rings, -1),
        "above": _overlaps(room, plan, rings, 1),
        "walls": [_wall(room, plan, rings, i, cells) for i in range(len(ring))],
        "openings": [_opening(e, ring, plan) for e in plan["openings"] if e["room"] == room["id"]],
        "heat_sources": [_heat_source(e, ring) for e in plan["heat_sources"] if e["room"] == room["id"]],
        "notes": room.get("notes", ""),
    }


def _ceiling(cells: Optional[CeilingCells]) -> dict[str, Any]:
    if cells is None:
        return {"shape": "unknown", "mean_m": None, "low_m": None, "high_m": None}
    low, high = np.percentile(cells.heights, [5, 95])
    typical = np.median(cells.heights) if cells.is_flat else np.mean(cells.heights)
    return {
        "shape": "flat" if cells.is_flat else "sloped",
        "mean_m": round(float(typical), 2),
        "low_m": round(float(low), 2),
        "high_m": round(float(high), 2),
    }


def _wall(
    room: dict[str, Any], plan: dict[str, Any], rings: dict[str, list[Point]], index: int,
    cells: Optional[CeilingCells],
) -> dict[str, Any]:
    start, end = edges(rings[room["id"]])[index]
    a, b = np.asarray(start), np.asarray(end)
    length = float(np.linalg.norm(b - a))
    heights = None
    if cells is not None:
        stops = np.linspace(0, 1, max(2, math.ceil(length / 0.5) + 1))
        heights = [round(cells.height_at(tuple(a + (b - a) * t)), 2) for t in stops]
    mean = None if heights is None else (sum(heights) - (heights[0] + heights[-1]) / 2) / (len(heights) - 1)
    return {
        "start": list(start),
        "end": list(end),
        "length_m": round(length, 2),
        "azimuth_deg": round(outward_azimuth(start, end, plan["page_up_azimuth_deg"]), 1),
        "heights_m": heights,
        "area_m2": None if mean is None else round(length * mean, 2),
        "faces": _faces(room, plan, rings, a, b),
    }


def _faces(
    room: dict[str, Any], plan: dict[str, Any], rings: dict[str, list[Point]], a: np.ndarray, b: np.ndarray
) -> list[dict[str, Any]]:
    """What is on the wall's other side, in metres of wall, for each level the room reaches."""
    length = float(np.linalg.norm(b - a))
    along = (b - a) / length
    outward = np.array([along[1], -along[0]])
    count = max(1, round(length / _STEP_M))
    points = a + along * ((np.arange(count) + 0.5) * length / count)[:, None]
    faces = []
    for level in [room["level"], *room.get("also_on", [])]:
        found = np.full(count, "outside", dtype=object)
        for x0, y0, x1, y1 in plan.get("party_walls", []):
            near = points + outward * _WALL_REACH_M[1]
            found[(near[:, 0] > x0) & (near[:, 0] < x1) & (near[:, 1] > y0) & (near[:, 1] < y1)] = "neighbour"
        # Farthest first, so the nearest room beyond the wall is the one that stays.
        for reach in reversed(_WALL_REACH_M):
            for other in _rooms_on(plan, level):
                if other["id"] != room["id"]:
                    found[inside(points + outward * reach, rings[other["id"]])] = other["id"]
        seen = Counter(_without_wall_ends(list(found), length / count))
        faces += [{"level": level, "to": to, "length_m": round(n * length / count, 2)} for to, n in seen.items()]
    return faces


def _without_wall_ends(found: list[str], step_m: float) -> list[str]:
    """Give each short ``outside`` stretch to the room next to it on the same wall."""
    runs = [(to, len(list(group))) for to, group in groupby(found)]
    kept: list[str] = []
    for i, (to, count) in enumerate(runs):
        if to == "outside" and count * step_m <= _WALL_END_M and len(runs) > 1:
            to = runs[i - 1][0] if i else runs[1][0]
        kept += [to] * count
    return kept


def _rooms_on(plan: dict[str, Any], level: str) -> list[dict[str, Any]]:
    return [room for room in plan["rooms"] if level in (room["level"], *room.get("also_on", []))]


def _overlaps(
    room: dict[str, Any], plan: dict[str, Any], rings: dict[str, list[Point]], step: int
) -> dict[str, float]:
    """Share of the room's floor area under or over each room, ``ground``, ``roof`` or ``sky``."""
    order = [level["id"] for level in plan["levels"]]
    reached = [order.index(level) for level in (room["level"], *room.get("also_on", []))]
    index = (max(reached) if step > 0 else min(reached)) + step
    beyond = ("sky" if room.get("kind") == "terrace" else "roof") if step > 0 else "ground"
    ring = rings[room["id"]]
    corners = np.array(ring)
    axes = [np.arange(corners[:, i].min() + 0.05, corners[:, i].max(), _STEP_M) for i in (0, 1)]
    points = np.stack(np.meshgrid(*axes), axis=-1).reshape(-1, 2)
    points = points[inside(points, ring)]
    # Off every room of the next floor: inside a wall, or beyond the building's edge.
    off_plan = "no_room_above" if step > 0 else "no_room_below"
    found = np.full(len(points), off_plan if 0 <= index < len(order) else beyond, dtype=object)
    if 0 <= index < len(order):
        for other in _rooms_on(plan, order[index]):
            found[inside(points, rings[other["id"]])] = other["id"]
    return {to: round(n / len(points), 2) for to, n in Counter(found).most_common()}


def _opening(entry: dict[str, Any], ring: list[Point], plan: dict[str, Any]) -> dict[str, Any]:
    kept = {k: entry[k] for k in ("id", "kind", "to", "glazing", "shape", "source", "note") if k in entry}
    kept.setdefault("shape", "rectangle")
    if entry["kind"] in _GLAZED:
        kept.setdefault("glazing", "unknown")
    if entry["kind"] == "skylight":
        x0, y0, x1, y1 = entry["rect"]
        return {**kept, "rect": entry["rect"], "area_m2": round((x1 - x0) * (y1 - y0), 2)}
    wall = wall_index(ring, entry["start"], entry["end"])
    width = math.dist(entry["start"], entry["end"])
    fill = math.pi / 4 if kept["shape"] == "round" else 1.0
    return {
        **kept,
        "wall": wall,
        "azimuth_deg": round(outward_azimuth(*edges(ring)[wall], plan["page_up_azimuth_deg"]), 1),
        "start": entry["start"],
        "end": entry["end"],
        "bottom_m": entry["bottom_m"],
        "width_m": round(width, 2),
        "height_m": entry["height_m"],
        "area_m2": round(width * entry["height_m"] * fill, 2),
    }


def _heat_source(entry: dict[str, Any], ring: list[Point]) -> dict[str, Any]:
    kept = {k: v for k, v in entry.items() if k != "room"}
    return {**kept, "position": entry.get("position", "seen"), "wall": wall_index(ring, entry["start"], entry["end"])}


def _checks(plan: dict[str, Any], rooms: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Each acceptance check as ``pass``, ``fail`` or ``unknown``, with its evidence."""
    off = [(r["id"], abs(r["area_m2"] / r["plan_area_m2"] - 1)) for r in rooms]
    wide = [f"{name} {share:.0%}" for name, share in off if share > AREA_TOLERANCE]
    indoor = [r for r in rooms if r["kind"] != "terrace"]
    unmeasured = [r["id"] for r in indoor if r["ceiling"]["mean_m"] is None]
    expected = plan.get("expected_counts", {})
    counts = Counter(e["kind"] for e in plan["openings"] + plan["heat_sources"])
    short = [f"{kind}: {counts[kind]} of {n}" for kind, n in expected.items() if counts[kind] != n]
    unseen = [e["id"] for e in plan["heat_sources"] if e.get("position", "seen") != "seen"]
    return [
        {
            "check": "Room areas within 5% of the plan",
            "result": "fail" if wide else "pass",
            "detail": ", ".join(wide) or f"largest difference {max(share for _, share in off):.1%}",
        },
        {
            "check": "Ceiling height measured in every room",
            "result": "unknown" if unmeasured else "pass",
            "detail": f"not measured: {', '.join(unmeasured)}" if unmeasured else f"{len(indoor)} rooms",
        },
        {
            "check": "Every window, AC unit and radiator listed",
            "result": "unknown" if not expected else "fail" if short else "pass",
            "detail": ", ".join(short) or ", ".join(f"{kind}: {counts[kind]}" for kind in expected) or "no expected_counts in the plan",
        },
        {
            "check": "Every heat source seen where it is drawn",
            "result": "unknown" if unseen else "pass",
            "detail": f"position not confirmed: {', '.join(unseen)}" if unseen else f"{len(plan['heat_sources'])} seen",
        },
    ]

"""Load and check the house plan file: the rooms, openings and heat sources to model.

The file is private data typed in from the floor plan; ``docs/climate/house-model.md`` gives
its fields. Every problem is reported by the id of the entry that has it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from src.energy.house_model.polygons import (
    Point,
    distance_to_segment,
    edges,
    signed_area,
)

PLAN_SCHEMA_VERSION = 1
OPENING_KINDS = ("window", "glass_door", "door", "garage_door", "open", "skylight")
HEAT_SOURCE_KINDS = ("ac_indoor", "radiator")
# How far an opening or heat source may sit off its room's wall line and still belong to it.
_ON_WALL_M = 0.12


class PlanError(ValueError):
    """The plan file is incomplete or contradicts itself."""


def load_plan(path: Path) -> dict[str, Any]:
    """The checked plan."""
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise PlanError(f"{path.name} is not valid JSON: {err}") from err
    check_plan(plan)
    return plan


def check_plan(plan: dict[str, Any]) -> None:
    """Raise :class:`PlanError` listing everything wrong with the plan."""
    if plan.get("schema_version") != PLAN_SCHEMA_VERSION:
        raise PlanError(f"schema_version must be {PLAN_SCHEMA_VERSION}.")
    missing = [k for k in ("page_up_azimuth_deg", "levels", "rooms", "openings", "heat_sources") if k not in plan]
    if missing:
        raise PlanError(f"The plan has no {', '.join(missing)}.")
    levels = {level["id"] for level in plan["levels"]}
    rooms = {room["id"]: room for room in plan["rooms"]}
    problems = [] if len(rooms) == len(plan["rooms"]) else ["Two rooms share an id."]
    for room in plan["rooms"]:
        problems += _room_problems(room, levels)
    for entry in plan["openings"]:
        problems += _entry_problems(entry, rooms, OPENING_KINDS)
    for entry in plan["heat_sources"]:
        problems += _entry_problems(entry, rooms, HEAT_SOURCE_KINDS)
    if problems:
        raise PlanError("\n".join(problems))


def wall_index(polygon: list[Point], start: Point, end: Point) -> int:
    """The room edge both ends lie on; raises :class:`PlanError` when there is none."""
    ends = np.array([start, end], dtype=float)
    off = [float(distance_to_segment(ends, a, b).max()) for a, b in edges(polygon)]
    if min(off) > _ON_WALL_M:
        raise PlanError(f"is {min(off):.2f} m off every wall of its room")
    return int(np.argmin(off))


def _room_problems(room: dict[str, Any], levels: set[str]) -> list[str]:
    name = f"Room {room.get('id')}"
    problems = []
    if room.get("level") not in levels:
        problems.append(f"{name} is on an unknown level.")
    if len(room.get("polygon", [])) < 3 or abs(signed_area(room["polygon"])) < 0.1:
        problems.append(f"{name} has no floor polygon.")
    if not room.get("plan_dimensions_m"):
        problems.append(f"{name} has no plan_dimensions_m to check its area against.")
    return problems


def _entry_problems(entry: dict[str, Any], rooms: dict[str, Any], kinds: tuple[str, ...]) -> list[str]:
    name = f"{entry.get('kind')} {entry.get('id')}"
    if entry.get("kind") not in kinds:
        return [f"{name} is not one of {', '.join(kinds)}."]
    if entry.get("room") not in rooms:
        return [f"{name} is in an unknown room."]
    if not entry.get("source"):
        return [f"{name} does not say where its size and position come from."]
    if entry["kind"] == "skylight":
        return [] if len(entry.get("rect", [])) == 4 else [f"{name} has no rect."]
    absent = [key for key in ("start", "end", "bottom_m", "height_m") if key not in entry]
    if absent:
        return [f"{name} has no {', '.join(absent)}."]
    try:
        wall_index(rooms[entry["room"]]["polygon"], entry["start"], entry["end"])
    except PlanError as err:
        return [f"{name} {err}."]
    return []

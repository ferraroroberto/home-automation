"""Read a phone scan: the point cloud for heights, the room table for a cross-check.

The scan and the plan share no origin, so each floor of the plan is fitted onto the
scan before anything is measured. Walls show in a horizontal slice of the cloud as
dense lines; the fit slides and turns the plan's outline until it covers them best.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np

from src.energy.house_model.polygons import Point, distance_to_segment, edges, inside

_PLY_TYPES = {
    "char": "i1", "uchar": "u1", "short": "<i2", "ushort": "<u2",
    "int": "<i4", "uint": "<u4", "float": "<f4", "double": "<f8",
    "int8": "i1", "uint8": "u1", "int16": "<i2", "uint16": "<u2",
    "int32": "<i4", "uint32": "<u4", "float32": "<f4", "float64": "<f8",
}

_GRID_M = 0.05
_CEILING_CELL_M = 0.2
# The coarse search only has to land near the answer, so it tests one outline point in four.
_COARSE_EVERY = 4
# A room whose ceiling varies less than this from cell to cell is level; the rest is scan noise.
_FLAT_SPREAD_M = 0.25


class CaptureError(ValueError):
    """The scan cannot be read or does not fit the plan."""


@dataclass(frozen=True)
class Placement:
    """How one floor of the plan sits in the scan: turn about the pivot, then shift."""

    turn_deg: float
    shift: Point
    pivot: Point
    wall_match: float

    def to_plan(self, points: np.ndarray) -> np.ndarray:
        """Scan ``(n, 2)`` positions in plan coordinates."""
        return (points - np.asarray(self.shift)) @ _turn(self.turn_deg) + np.asarray(self.pivot)


@dataclass(frozen=True)
class CeilingCells:
    """Measured height above the room's floor, on a grid over the room."""

    centres: np.ndarray
    heights: np.ndarray

    @property
    def is_flat(self) -> bool:
        low, high = np.percentile(self.heights, [10, 90])
        return bool(high - low < _FLAT_SPREAD_M)

    def height_at(self, point: Point) -> float:
        """Median of the nearest cells, so one lamp or beam does not set the height."""
        if self.is_flat:
            return float(np.median(self.heights))
        distance = np.linalg.norm(self.centres - np.asarray(point), axis=1)
        return float(np.median(self.heights[np.argsort(distance)[:5]]))


def read_point_cloud(path: Path) -> np.ndarray:
    """The ``(n, 3)`` positions of a binary little-endian PLY, in metres, z up."""
    raw = path.read_bytes()
    end = raw.find(b"end_header")
    if not raw.startswith(b"ply") or end < 0:
        raise CaptureError(f"{path.name} is not a PLY file.")
    body = raw.index(b"\n", end) + 1
    header = raw[:end].decode("ascii", errors="replace").split("\n")
    if not any(line.strip() == "format binary_little_endian 1.0" for line in header):
        raise CaptureError(f"{path.name} is not a binary little-endian PLY; export it as binary.")
    count, fields, element = 0, [], ""
    for line in header:
        words = line.split()
        if words[:1] == ["element"]:
            if words[1] != "vertex" and not count:
                raise CaptureError(f"{path.name} does not start with its points.")
            element = words[1]
            count = int(words[2]) if element == "vertex" else count
        elif words[:1] == ["property"] and element == "vertex":
            if words[1] not in _PLY_TYPES:
                raise CaptureError(f"{path.name} has a point field of type {words[1]}, which is not read.")
            fields.append((words[2], _PLY_TYPES[words[1]]))
    if not {"x", "y", "z"} <= {name for name, _ in fields}:
        raise CaptureError(f"{path.name} has no x, y and z for its points.")
    dtype = np.dtype(fields)
    if not count or len(raw) - body < count * dtype.itemsize:
        raise CaptureError(f"{path.name} is cut short; export it again.")
    table = np.frombuffer(raw, dtype=dtype, count=count, offset=body)
    return np.stack([table["x"], table["y"], table["z"]], axis=1).astype(float)


def read_room_areas(path: Path) -> dict[str, float]:
    """Floor area per room from the scan app's CSV (``Floor, Room, Description, Value``)."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    areas = {
        row["Room"]: float(row["Value"])
        for row in rows
        if (row.get("Description") or "").startswith("Floor area")
    }
    if not areas:
        raise CaptureError(f"{path.name} lists no room floor areas.")
    return areas


def place_floor(cloud: np.ndarray, polygons: Sequence[Sequence[Point]], slice_m: tuple[float, float]) -> Placement:
    """Fit one floor's room outlines onto the walls in a horizontal slice of the scan."""
    band = cloud[(cloud[:, 2] > slice_m[0]) & (cloud[:, 2] < slice_m[1])][:, :2]
    if len(band) < 1000:
        raise CaptureError(f"The scan has almost no points between {slice_m[0]:.1f} and {slice_m[1]:.1f} m.")
    outline = _outline_points(polygons)
    pivot = (outline.min(axis=0) + outline.max(axis=0)) / 2
    low = np.percentile(band, 0.5, axis=0) - 6
    size = np.ceil((np.percentile(band, 99.5, axis=0) + 6 - low) / _GRID_M).astype(int)
    grid = _wall_grid(band, low, size)

    centre = np.median(band, axis=0)
    best = (-1.0, 0.0, float(centre[0]), float(centre[1]))
    for turn_step, turn_reach, shift_step, shift_reach, every in (
        (2.0, 12.0, 0.2, 4.0, _COARSE_EVERY), (0.5, 2.0, 0.05, 0.3, 1),
    ):
        _, turn0, x0, y0 = best
        best = (-1.0, turn0, x0, y0)
        shifts = np.arange(-shift_reach, shift_reach + shift_step / 2, shift_step)
        for turn in np.arange(turn0 - turn_reach, turn0 + turn_reach + turn_step / 2, turn_step):
            turned = (outline[::every] - pivot) @ _turn(turn).T
            for x in x0 + shifts:
                column = np.clip(((turned[:, 0] + x - low[0]) / _GRID_M).astype(int), 0, size[0] - 1)
                rows = np.clip(
                    ((turned[:, 1][:, None] + y0 + shifts - low[1]) / _GRID_M).astype(int), 0, size[1] - 1
                )
                scores = grid[column[:, None], rows].sum(axis=0)
                top = int(np.argmax(scores))
                if scores[top] > best[0]:
                    best = (float(scores[top]), float(turn), float(x), float(y0 + shifts[top]))
    _, turn, x, y = best
    cells = np.clip((((outline - pivot) @ _turn(turn).T + [x, y] - low) / _GRID_M).astype(int), 0, size - 1)
    seen = _spread(np.histogram2d(*((band - low) / _GRID_M).T, bins=size, range=[[0, size[0]], [0, size[1]]])[0], 2)
    match = float((seen[cells[:, 0], cells[:, 1]] > 0).mean())
    return Placement(turn, (x, y), (float(pivot[0]), float(pivot[1])), match)


def floor_height(z: np.ndarray, expected_m: float) -> float:
    """The densest level within 0.2 m of where the floor is expected."""
    near = z[np.abs(z - expected_m) < 0.2]
    if len(near) < 50:
        raise CaptureError(f"The scan shows no floor near {expected_m:.2f} m.")
    counts, bounds = np.histogram(near, bins=np.arange(expected_m - 0.2, expected_m + 0.21, 0.02))
    return float(bounds[int(np.argmax(counts))] + 0.01)


def ceiling_cells(points: np.ndarray, polygon: Sequence[Point], floor_m: float, reach_m: tuple[float, float]) -> CeilingCells:
    """Highest point per cell of the room, between the two heights above its floor.

    ``points`` are the scan's, with x and y already in plan coordinates. Cells within
    15 cm of a wall are left out: the wall itself, or the next room, would set them.
    """
    height = points[:, 2] - floor_m
    room = points[(height > reach_m[0]) & (height < reach_m[1]) & inside(points[:, :2], polygon)]
    if len(room):
        clear = np.min([distance_to_segment(room[:, :2], a, b) for a, b in edges(polygon)], axis=0) > 0.15
        room = room[clear]
    if len(room) < 50:
        raise CaptureError("The scan shows no ceiling in this room.")
    keys, owner = np.unique(np.floor(room[:, :2] / _CEILING_CELL_M).astype(int), axis=0, return_inverse=True)
    top = np.full(len(keys), -np.inf)
    np.maximum.at(top, owner.ravel(), room[:, 2] - floor_m)
    return CeilingCells((keys + 0.5) * _CEILING_CELL_M, top)


def _turn(degrees: float) -> np.ndarray:
    angle = np.radians(degrees)
    return np.array([[np.cos(angle), -np.sin(angle)], [np.sin(angle), np.cos(angle)]])


def _outline_points(polygons: Sequence[Sequence[Point]]) -> np.ndarray:
    pieces = []
    for polygon in polygons:
        for start, end in edges(polygon):
            a, b = np.asarray(start, dtype=float), np.asarray(end, dtype=float)
            steps = max(2, int(np.linalg.norm(b - a) / _GRID_M))
            pieces.append(a + (b - a) * np.linspace(0, 1, steps)[:, None])
    return np.concatenate(pieces)


def _spread(grid: np.ndarray, reach: int, sigma: float = 1.0) -> np.ndarray:
    offsets = range(-reach, reach + 1)
    return sum(
        np.roll(np.roll(grid, a, axis=0), b, axis=1) * np.exp(-(a * a + b * b) / (2 * sigma * sigma))
        for a in offsets for b in offsets
    )


def _wall_grid(band: np.ndarray, low: np.ndarray, size: np.ndarray) -> np.ndarray:
    counts, _, _ = np.histogram2d(
        *((band - low) / _GRID_M).T, bins=size, range=[[0, size[0]], [0, size[1]]]
    )
    # The log keeps one densely scanned wall from outvoting all the others.
    return _spread(np.log1p(counts), 2)

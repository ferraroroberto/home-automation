"""Plane geometry the house model needs: areas, containment, triangles, bearings.

Coordinates are metres on the floor plan, x to the plan's right and y up the page.
Polygons are open rings of ``(x, y)`` corners in either winding.
"""

from __future__ import annotations

import math
from typing import Sequence

import numpy as np

Point = tuple[float, float]


def signed_area(polygon: Sequence[Point]) -> float:
    """Shoelace area, positive when the corners run counter-clockwise."""
    ring = list(polygon)
    pairs = zip(ring, ring[1:] + ring[:1])
    return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in pairs) / 2


def counter_clockwise(polygon: Sequence[Point]) -> list[Point]:
    """The same corners, ordered so the inside is on the left of every edge."""
    ring = [(float(x), float(y)) for x, y in polygon]
    return ring if signed_area(ring) > 0 else ring[::-1]


def edges(polygon: Sequence[Point]) -> list[tuple[Point, Point]]:
    """Consecutive corner pairs, closing the ring."""
    ring = list(polygon)
    return list(zip(ring, ring[1:] + ring[:1]))


def inside(points: np.ndarray, polygon: Sequence[Point]) -> np.ndarray:
    """Boolean mask of the ``(n, 2)`` points that fall inside the polygon."""
    mask = np.zeros(len(points), dtype=bool)
    for (x1, y1), (x2, y2) in edges(polygon):
        if y1 == y2:
            continue
        crosses = (points[:, 1] > min(y1, y2)) & (points[:, 1] <= max(y1, y2))
        mask ^= crosses & (points[:, 0] < x1 + (points[:, 1] - y1) * (x2 - x1) / (y2 - y1))
    return mask


def distance_to_segment(points: np.ndarray, start: Point, end: Point) -> np.ndarray:
    """Distance from each ``(n, 2)`` point to the segment."""
    origin = np.asarray(start, dtype=float)
    along = np.asarray(end, dtype=float) - origin
    t = np.clip(((points - origin) @ along) / float(along @ along), 0.0, 1.0)
    return np.linalg.norm(points - origin - t[:, None] * along, axis=1)


def outward_azimuth(start: Point, end: Point, page_up_azimuth_deg: float) -> float:
    """Compass bearing a wall faces, for an edge of a counter-clockwise ring."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    return (math.degrees(math.atan2(dy, -dx)) + page_up_azimuth_deg) % 360


def triangulate(polygon: Sequence[Point]) -> list[list[Point]]:
    """Ear-clip a simple polygon into triangles."""
    ring = counter_clockwise(polygon)
    triangles: list[list[Point]] = []
    while len(ring) > 3:
        for i, corner in enumerate(ring):
            before, after = ring[i - 1], ring[(i + 1) % len(ring)]
            triangle = [before, corner, after]
            area = signed_area(triangle)
            others = [p for p in ring if p not in triangle]
            if area > 1e-9 and not any(_in_triangle(p, triangle) for p in others):
                triangles.append(triangle)
                ring.pop(i)
                break
            if abs(area) <= 1e-9:
                ring.pop(i)
                break
        else:
            raise ValueError("The floor polygon crosses itself; check the plan's corners.")
    return triangles + [ring]


def _in_triangle(point: Point, triangle: Sequence[Point]) -> bool:
    return all(signed_area([a, b, point]) >= -1e-9 for a, b in edges(triangle))

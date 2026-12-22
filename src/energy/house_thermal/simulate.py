"""Run the heat network hour by hour.

One implicit Euler step an hour: ``(C + G) T_new = C T_old + G_b T_b + Q``. It cannot
blow up however fast a small room reacts. The results page runs the same step in
JavaScript, and a test holds the two together.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from src.energy.house_thermal.network import BOUNDARIES


@dataclass(frozen=True)
class System:
    """The network as matrices; a leading axis holds one copy per parameter set."""

    capacity: np.ndarray  # (sets, nodes)
    step: np.ndarray  # (sets, nodes, nodes), the inverse of C + G
    boundary: np.ndarray  # (sets, nodes, 3)


def assemble(network: dict[str, Any], link_scale: np.ndarray, capacity_scale: np.ndarray) -> System:
    """Matrices for each row of ``link_scale`` (sets, links) and ``capacity_scale`` (sets, nodes)."""
    nodes = {node: i for i, node in enumerate(network["nodes"])}
    sets, count = len(link_scale), len(nodes)
    inner = np.zeros((sets, count, count))
    boundary = np.zeros((sets, count, len(BOUNDARIES)))
    for i, link in enumerate(network["links"]):
        ua = link["ua"] * link_scale[:, i]
        a = nodes[link["a"]]
        inner[:, a, a] += ua
        if link["b"] in BOUNDARIES:
            boundary[:, a, BOUNDARIES.index(link["b"])] += ua
        else:
            b = nodes[link["b"]]
            inner[:, b, b] += ua
            inner[:, a, b] -= ua
            inner[:, b, a] -= ua
    capacity = np.array([network["capacity"][node] for node in network["nodes"]]) * capacity_scale
    diagonal = np.arange(count)
    inner[:, diagonal, diagonal] += capacity
    return System(capacity, np.linalg.inv(inner), boundary)


def run(system: System, start: np.ndarray, boundaries: np.ndarray, heat: Callable[[int], np.ndarray]) -> np.ndarray:
    """Node temperatures (hours, sets, nodes) for known boundary temperatures and heat in W."""
    state = np.broadcast_to(start, system.capacity.shape).copy()
    out = np.empty((len(boundaries), *state.shape))
    for hour, outside in enumerate(boundaries):
        right = system.capacity * state + system.boundary @ outside + heat(hour)
        state = np.einsum("sij,sj->si", system.step, right)
        out[hour] = state
    return out

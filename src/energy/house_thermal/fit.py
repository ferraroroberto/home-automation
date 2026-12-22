"""Fit the network's unknowns to the recorded room temperatures, and test it on days kept apart.

Every unknown is a multiplier on an assumed value, pulled back towards 1 by how sure
that value is. What the recordings cannot tell apart therefore stays at the assumption
instead of drifting. The simulation runs freely through all the hours: it never sees a
measured temperature after the start, so an error on a day kept apart is a real forecast error.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from src.energy.house_thermal.network import LOSS_PATHS
from src.energy.house_thermal.recordings import Recordings
from src.energy.house_thermal.simulate import assemble, run
from src.energy.house_thermal.weather import Weather

# How far each unknown may stray, as the standard deviation of its logarithm.
_ROOM_SPREAD = {"loss": 0.35, "mass": 0.4, "sun": 0.5, "ac": 0.25}
_HOUSE_SPREAD = {"loss": 0.35, "mass": 0.4, "depth": 0.4, "sun": 0.5, "film": 0.5, "into_depth": 0.5,
                 "open": 0.7, "door": 0.7, "inside": 0.3, "ground": 0.25, "earth": 0.4, "party": 0.25, "gains": 0.3}
# Link paths whose unknown goes by another name; the others share theirs.
_SHARED = {"partition": "inside", "floor": "inside", "depth": "into_depth"}
# The unit's own sensor sits high on the wall: a fixed error, and one while its fan runs, in °C.
_SENSOR_SPREAD = {"offset": 0.5, "offset_running": 1.0}
# Hours of one day err together, so a day counts as one reading with a 0.5 °C error.
_ERROR_C = 0.5 * np.sqrt(24)
_WARM_UP_H = 120
_DAY_H = 24
_WEEK_H = 7 * _DAY_H
# One week in four, counted back from the newest, is kept out of the fit.
_HELD_OUT_EVERY = 4
_ROUNDS = 12
_NUDGE = 1e-3


@dataclass(frozen=True)
class Problem:
    """Everything the fit reads."""

    network: dict[str, Any]
    sensed: list[str]  # room ids, in the recordings' column order
    recordings: Recordings
    weather: Weather
    boundaries: np.ndarray
    efficiency: np.ndarray


@dataclass(frozen=True)
class Fit:
    """The fitted unknowns, their spread, and the run they give."""

    names: list[str]
    x: np.ndarray  # in standard deviations from the assumption
    covariance: np.ndarray
    problem: Problem
    held_out: np.ndarray  # one flag an hour
    temperatures: np.ndarray  # (hours, nodes)
    predicted: np.ndarray  # sensor readings, (hours, sensed rooms)


def parameter_names(sensed: list[str]) -> list[str]:
    """One name per unknown: ``<room>:<what>`` for a room with a sensor, ``house:<what>`` for the rest."""
    per_room = [f"{room}:{what}" for room in sensed for what in (*_ROOM_SPREAD, *_SENSOR_SPREAD)]
    return per_room + [f"house:{what}" for what in _HOUSE_SPREAD]


def factors(names: list[str], x: np.ndarray) -> dict[str, np.ndarray]:
    """Each unknown's real value: a multiplier, or °C for the sensor errors."""
    spreads = {**_ROOM_SPREAD, **_HOUSE_SPREAD}
    out = {}
    for i, name in enumerate(names):
        what = name.split(":")[1]
        out[name] = x[:, i] * _SENSOR_SPREAD[what] if what in _SENSOR_SPREAD else np.exp(x[:, i] * spreads[what])
    return out


def scales(network: dict[str, Any], sensed: list[str], value: dict[str, np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """Multipliers for every link and every node's capacity."""
    def owner(room: str) -> str:
        return room if room in sensed else "house"

    links = []
    for link in network["links"]:
        if link["path"] in LOSS_PATHS:
            links.append(value[f"{owner(link['room'])}:loss"])
        else:
            links.append(value[f"house:{_SHARED.get(link['path'], link['path'])}"])
    capacities = [
        value["house:depth"] if node.endswith((".mass", ".earth")) else value[f"{owner(node.rsplit('.', 1)[0])}:mass"]
        for node in network["nodes"]
    ]
    return np.stack(links, axis=1), np.stack(capacities, axis=1)


def heat_inputs(problem: Problem, value: dict[str, np.ndarray]) -> np.ndarray:
    """Sun, people and AC heat into each node, W (hours, sets, nodes)."""
    network = problem.network
    nodes = {node: i for i, node in enumerate(network["nodes"])}
    sets = len(value["house:gains"])
    heat = np.zeros((len(problem.weather.hours), sets, len(nodes)))
    for surface in network["sunlit"]:
        owner = surface["room"] if surface["room"] in problem.sensed else "house"
        sun = problem.weather.on_surface(surface["azimuth_deg"]) * surface["gain_m2"]
        heat[:, :, nodes[surface["node"]]] += sun[:, None] * value[f"{owner}:sun"]
    for room, gain in network["gains_w"].items():
        heat[:, :, nodes[f"{room}.air"]] += gain * value["house:gains"]
    for i, room in enumerate(problem.sensed):
        warmth = problem.recordings.power_w[:, i] * problem.efficiency
        heat[:, :, nodes[f"{room}.air"]] += warmth[:, None] * value[f"{room}:ac"]
    return heat


def simulate(problem: Problem, names: list[str], x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Node temperatures (hours, sets, nodes) and what the sensors would read (hours, sets, rooms)."""
    value = factors(names, x)
    links, capacities = scales(problem.network, problem.sensed, value)
    heat = heat_inputs(problem, value)
    first = problem.recordings.temperature[:_DAY_H]
    typical = float(np.nanmean(first))
    start = np.array([
        np.nanmean(first[:, problem.sensed.index(room)]) if (room := node.rsplit(".", 1)[0]) in problem.sensed else typical
        for node in problem.network["nodes"]
    ])
    nodes = run(assemble(problem.network, links, capacities), start, problem.boundaries, lambda hour: heat[hour])
    columns = [problem.network["nodes"].index(f"{room}.air") for room in problem.sensed]
    offset = np.stack([value[f"{room}:offset"] for room in problem.sensed], axis=1)
    running = np.stack([value[f"{room}:offset_running"] for room in problem.sensed], axis=1)
    return nodes, nodes[:, :, columns] + offset + problem.recordings.running[:, None, :] * running


def held_out_hours(count: int) -> np.ndarray:
    """Flags for the weeks kept out of the fit, the newest one included.

    The first week never is: the simulation starts from its first day's temperatures.
    """
    hours = np.arange(count)
    weeks_back = (count - 1 - hours) // _WEEK_H
    return (weeks_back % _HELD_OUT_EVERY == 0) & (hours >= _WEEK_H)


def fit(problem: Problem) -> Fit:
    """Damped least squares over every unknown at once."""
    names = parameter_names(problem.sensed)
    count = len(problem.weather.hours)
    held_out = held_out_hours(count)
    used = ~held_out & (np.arange(count) >= _WARM_UP_H)
    measured = problem.recordings.temperature
    usable = used[:, None] & ~np.isnan(measured)

    def errors(x: np.ndarray) -> np.ndarray:
        _, predicted = simulate(problem, names, x)
        gap = (predicted - measured[:, None, :]).transpose(1, 0, 2)[:, usable] / _ERROR_C
        return np.concatenate([gap, x], axis=1)

    x = np.zeros(len(names))
    damping = 1e-2
    current = errors(x[None])[0]
    hessian = np.eye(len(names))
    for _ in range(_ROUNDS):
        slopes = (errors(x + _NUDGE * np.eye(len(names))) - current) / _NUDGE
        hessian = slopes @ slopes.T
        step = np.linalg.solve(hessian + damping * np.diag(np.diag(hessian)), -slopes @ current)
        tried = errors((x + step)[None])[0]
        gained = float(current @ current - tried @ tried)
        if gained > 0:
            x, current, damping = x + step, tried, damping / 5
            if gained < 1e-4 * float(current @ current):
                break
        else:
            damping *= 10
    nodes, predicted = simulate(problem, names, x[None])
    return Fit(names, x, np.linalg.inv(hessian), problem, held_out, nodes[:, 0], predicted[:, 0])


def accuracy(result: Fit) -> list[dict[str, Any]]:
    """Per room: the error on fitted and held-out days, beside the simplest possible forecast."""
    measured = result.problem.recordings.temperature
    late = np.arange(len(measured)) >= _WARM_UP_H
    yesterday = np.full_like(measured, np.nan)
    yesterday[_DAY_H:] = measured[:-_DAY_H]
    rows = []
    for i, room in enumerate(result.problem.sensed):
        gap = result.predicted[:, i] - measured[:, i]
        known = late & ~np.isnan(gap)
        apart = known & result.held_out
        naive = (yesterday - measured)[apart, i]
        rows.append({
            "room": room,
            "fitted_rmse_c": _rms(gap[known & ~result.held_out]),
            "held_out_rmse_c": _rms(gap[apart]),
            "held_out_bias_c": round(float(gap[apart].mean()), 2),
            "held_out_p90_c": round(float(np.percentile(np.abs(gap[apart]), 90)), 2),
            "yesterday_rmse_c": _rms(naive[~np.isnan(naive)]),
            "held_out_days": round(int(apart.sum()) / _DAY_H),
        })
    return rows


def _rms(values: np.ndarray) -> float:
    return round(float(np.sqrt(np.mean(values**2))), 2)

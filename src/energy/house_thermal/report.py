"""What the fitted model says: losses per room and path, warm-up times, and the what-if's inputs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import numpy as np

from src.energy.house_thermal.fit import (
    Fit,
    accuracy,
    factors,
    heat_inputs,
    scales,
    simulate,
)
from src.energy.house_thermal.network import BOUNDARIES, LOSS_PATHS
from src.energy.house_thermal.settings import Unit
from src.energy.house_thermal.simulate import assemble, run
from src.local_time import HOME_TZ

# The newest four weeks stand for winter; the what-if leaves out the first of them while it settles.
REFERENCE_H = 28 * 24
SETTLE_H = 7 * 24
_DRAWS = 60
_WARM_UP_C = 3.0
_WARM_UP_LIMIT_H = 24
_COOL_DOWN_H = 8


def build_report(result: Fit, units: tuple[Unit, ...]) -> dict[str, Any]:
    """Everything the results page shows, as plain JSON values."""
    network = result.problem.network
    errors = {row["room"]: row for row in accuracy(result)}
    losses = _losses(result)
    pace = _pace(result)
    rooms = [
        {**room, "sensor": room["id"] in errors, "accuracy": errors.get(room["id"]), "pace": pace.get(room["id"]), **losses[room["id"]]}
        for room in network["rooms"]
    ]
    rooms.sort(key=lambda room: -room["loss_w"])
    return {
        "from": _day(result.problem.weather.hours[0]),
        "to": _day(result.problem.weather.hours[-1]),
        "reference_from": _day(result.problem.weather.hours[-REFERENCE_H]),
        "outdoor_mean_c": round(float(result.problem.weather.outdoor[-REFERENCE_H:].mean()), 1),
        "rooms": rooms,
        "what_if": _what_if(result, units),
    }


def _day(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), HOME_TZ).date().isoformat()


def _losses(result: Fit) -> dict[str, dict[str, Any]]:
    """Mean heat lost outdoors over the reference weeks, W, with the spread the fit leaves open.

    ``from_earth_w`` and ``from_neighbour_w`` are what comes in through the floor and the shared wall.
    """
    network = result.problem.network
    rng = np.random.default_rng(0)
    drawn = rng.multivariate_normal(result.x, result.covariance, _DRAWS, check_valid="ignore")
    x = np.vstack([result.x, drawn])
    nodes, _ = simulate(result.problem, result.names, x)
    links, _ = scales(network, result.problem.sensed, factors(result.names, x))
    mean = nodes[-REFERENCE_H:].mean(axis=0)
    outside = result.problem.boundaries[-REFERENCE_H:].mean(axis=0)
    index = {node: i for i, node in enumerate(network["nodes"])}
    # Heat to the earth is counted at the slab: what reaches the soil in a month is not what left the room.
    counted = (*LOSS_PATHS, "earth", "party")
    flows = {room["id"]: {path: np.zeros(len(x)) for path in counted} for room in network["rooms"]}
    for i, link in enumerate(network["links"]):
        if link["path"] in counted:
            far = outside[BOUNDARIES.index(link["b"])] if link["b"] in BOUNDARIES else mean[:, index[link["b"]]]
            flows[link["room"]][link["path"]] += link["ua"] * links[:, i] * (mean[:, index[link["a"]]] - far)
    out = {}
    for room, paths in flows.items():
        earth, party = paths.pop("earth"), paths.pop("party")
        total = sum(paths.values())
        out[room] = {
            "loss_w": round(float(total[0])),
            "loss_low_w": round(float(np.percentile(total[1:], 10))),
            "loss_high_w": round(float(np.percentile(total[1:], 90))),
            "paths_w": {path: round(float(flow[0])) for path, flow in paths.items()},
            "from_earth_w": round(float(-earth[0])),
            "from_neighbour_w": round(float(-party[0])),
            "mean_c": round(float(mean[0, index[f"{room}.air"]]), 1),
        }
    return out


def _pace(result: Fit) -> dict[str, dict[str, Any]]:
    """Per heated room: hours its own unit needs for 3 °C, and what it loses in a night without heat."""
    problem = result.problem
    x = result.x[None]
    value = factors(result.names, x)
    links, capacities = scales(problem.network, problem.sensed, value)
    system = assemble(problem.network, links, capacities)
    window = slice(-REFERENCE_H, None)
    outside = np.tile(problem.boundaries[window].mean(axis=0), (_WARM_UP_LIMIT_H, 1))
    ambient = (heat_inputs(problem, value) - _ac_heat(result))[window].mean(axis=0)
    local = np.array([datetime.fromtimestamp(float(h), HOME_TZ).hour for h in problem.weather.hours[window]])
    morning = result.temperatures[window][local == 6].mean(axis=0)
    evening = result.temperatures[window][local == 21].mean(axis=0)
    resting = run(system, morning, outside, lambda _: ambient)[:, 0]
    cooling = run(system, evening, outside, lambda _: ambient)[:, 0]
    out = {}
    for i, room in enumerate(problem.sensed):
        column = problem.network["nodes"].index(f"{room}.air")
        push = np.zeros_like(ambient)
        push[0, column] = _capacity_w(result, i)
        # The rise is measured against the same day without the unit, so the weather does not count.
        gained = run(system, morning, outside, lambda _, push=push: ambient + push)[:, 0, column] - resting[:, column]
        reached = np.nonzero(gained >= _WARM_UP_C)[0]
        out[room] = {
            "warm_up_h": int(reached[0]) + 1 if len(reached) else None,
            "warm_up_limit_h": _WARM_UP_LIMIT_H,
            "night_drop_c": round(float(evening[column] - cooling[_COOL_DOWN_H - 1, column]), 1),
        }
    return out


def _ac_heat(result: Fit) -> np.ndarray:
    """The recorded AC heat alone, W into each node (hours, 1, nodes)."""
    problem = result.problem
    value = factors(result.names, result.x[None])
    heat = np.zeros((len(problem.weather.hours), 1, len(problem.network["nodes"])))
    for i, room in enumerate(problem.sensed):
        column = problem.network["nodes"].index(f"{room}.air")
        heat[:, 0, column] = problem.recordings.power_w[:, i] * problem.efficiency * value[f"{room}:ac"][0]
    return heat


def _capacity_w(result: Fit, column: int) -> float:
    """The most heat the unit has been seen to give, W: the 95th percentile of its running hours."""
    recordings = result.problem.recordings
    heating = (recordings.running[:, column] == 1) & (recordings.power_w[:, column] > 0)
    if not heating.any():
        return 0.0
    multiplier = float(factors(result.names, result.x[None])[f"{result.problem.sensed[column]}:ac"][0])
    return float(np.percentile(recordings.power_w[heating, column] * result.problem.efficiency[heating], 95)) * multiplier


def _what_if(result: Fit, units: tuple[Unit, ...]) -> dict[str, Any]:
    """The fitted network and the reference weeks' weather, for the page to run again with changes."""
    problem, network = result.problem, result.problem.network
    value = factors(result.names, result.x[None])
    links, capacities = scales(network, problem.sensed, value)
    window = slice(-REFERENCE_H, None)
    ambient = (heat_inputs(problem, value) - _ac_heat(result))[window, 0]
    warmed = np.nonzero(np.abs(ambient).max(axis=0) > 0)[0]
    local = [datetime.fromtimestamp(float(h), HOME_TZ).hour for h in problem.weather.hours[window]]
    return {
        "nodes": network["nodes"],
        "boundaries": list(BOUNDARIES),
        "capacity": [round(network["capacity"][n] * float(capacities[0, i]), 2) for i, n in enumerate(network["nodes"])],
        "links": [{**link, "ua": round(link["ua"] * float(links[0, i]), 4)} for i, link in enumerate(network["links"])],
        "start": np.round(result.temperatures[-REFERENCE_H - 1], 2).tolist(),
        "outside": np.round(problem.boundaries[window], 2).tolist(),
        "heat": {network["nodes"][i]: np.round(ambient[:, i], 1).tolist() for i in warmed},
        "hour": local,
        "settle_h": SETTLE_H,
        "units": [_unit(result, i, np.array(local)) for i in range(len(units))],
    }


def _unit(result: Fit, column: int, local: np.ndarray) -> dict[str, Any]:
    """One unit as the reference weeks saw it: usual hours, usual reading while on, and its limits."""
    problem, room = result.problem, result.problem.sensed[column]
    value = factors(result.names, result.x[None])
    window = slice(-REFERENCE_H, None)
    running = problem.recordings.running[window, column]
    reading = problem.recordings.temperature[window, column]
    share = np.array([running[local == hour].mean() for hour in range(24)])
    # As many hours a day as the unit really ran, at the times it ran most.
    busiest = set(np.argsort(-share, kind="stable")[:round(float(share.sum()))].tolist())
    warm = reading[(running == 1) & ~np.isnan(reading)]
    counted = problem.recordings.power_w[window, column][SETTLE_H:]
    return {
        "room": room,
        "on": [hour in busiest for hour in range(24)],
        "target_c": round(float(np.median(warm)) * 2) / 2 if len(warm) else 18.0,
        "sensor_offset_c": round(float(value[f"{room}:offset"][0] + value[f"{room}:offset_running"][0]), 2),
        "max_heat_w": round(_capacity_w(result, column)),
        "heat_per_w": np.round(problem.efficiency[window] * float(value[f"{room}:ac"][0]), 3).tolist(),
        "metered_kwh_day": round(float(counted.sum()) / 1000 / (len(counted) / 24), 2),
    }

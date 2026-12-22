"""Hourly room temperatures and AC power out of the telemetry store.

Several units share one metered circuit with ordinary loads. The circuit's median while
none of its units runs is taken off, and the rest is split between the running units by
how long each ran and how far its room was below target. An hour above what the units can
draw holds another appliance, so it gets the circuit's usual AC draw instead.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np

from src import telemetry
from src.energy.house_thermal.settings import Unit

HOUR_S = 3600


class RecordingsError(ValueError):
    """The recorded data cannot support a fit; the message says why."""


@dataclass(frozen=True)
class Recordings:
    """One row an hour, one column a unit; ``nan`` where nothing was recorded."""

    hours: np.ndarray  # epoch seconds
    temperature: np.ndarray  # what the unit's own sensor reads, °C
    running: np.ndarray  # share of the hour the unit was on
    power_w: np.ndarray  # electricity the unit drew, positive when heating
    replaced: np.ndarray  # share of each unit's running hours that got the usual draw


def read_recordings(units: tuple[Unit, ...], since: int, until: int, db: Optional[Path] = None) -> Recordings:
    """Load ``since <= hour < until``; raises :class:`RecordingsError` when a unit has no data."""
    hours = np.arange(since, until, HOUR_S)
    ids = [unit.unit_id for unit in units]
    span = {"since": since, "until": until, "path": db}
    temperature = _table(telemetry.read_hourly_averages(domain="hvac", metric="room_temperature", **span), "avg_num", ids, hours)
    target = _table(telemetry.read_hourly_averages(domain="hvac", metric="set_temperature", **span), "avg_num", ids, hours)
    circuits = sorted({unit.circuit for unit in units})
    drawn = _table(telemetry.read_hourly_averages(domain="circuit", metric="power_w", **span), "avg_num", circuits, hours)
    silent = [unit.room for i, unit in enumerate(units) if np.isnan(temperature[:, i]).all()]
    silent += [circuit for i, circuit in enumerate(circuits) if np.isnan(drawn[:, i]).all()]
    if silent:
        raise RecordingsError(f"Nothing recorded for {', '.join(silent)}")
    running = _running(telemetry.read_hourly_states(domain="hvac", metric="power", **span), ids, hours)
    cooling = _cooling(telemetry.read_hourly_states(domain="hvac", metric="operation_mode", **span), ids, hours)
    wanted = running * (1 + np.nan_to_num(np.clip(target - temperature, 0, None)))
    power = np.zeros_like(running)
    replaced = np.zeros(len(units))
    for i, circuit in enumerate(circuits):
        members = [j for j, unit in enumerate(units) if unit.circuit == circuit]
        most = np.array([units[j].max_w for j in members])
        power[:, members], odd = _split(drawn[:, i], running[:, members], wanted[:, members], most, circuit)
        replaced[members] = [odd[running[:, j] > 0].mean() if (running[:, j] > 0).any() else 0.0 for j in members]
    return Recordings(hours, temperature, running, np.where(cooling, -power, power), replaced)


def _split(
    drawn: np.ndarray, running: np.ndarray, wanted: np.ndarray, most: np.ndarray, circuit: str
) -> tuple[np.ndarray, np.ndarray]:
    """Each unit's share of the circuit, and the hours that got the usual draw instead of the metered one."""
    known = ~np.isnan(drawn)
    idle = known & (running.sum(axis=1) == 0)
    if not idle.any():
        raise RecordingsError(f"Circuit {circuit} has no hour with its AC units off, so its other loads are unknown")
    extra = np.clip(drawn - np.median(drawn[idle]), 0, None)
    limit = running @ most
    busy = running.sum(axis=1) > 0
    plain = busy & known & (extra <= limit)
    if busy.any() and not plain.any():
        raise RecordingsError(f"Circuit {circuit} never stays under its units' max_w")
    usual = np.median(extra[plain] / limit[plain]) if plain.any() else 0.0
    odd = busy & ~plain
    extra = np.where(odd, usual * limit, np.nan_to_num(extra))
    weight = wanted.sum(axis=1, keepdims=True)
    return np.divide(wanted, weight, out=np.zeros_like(wanted), where=weight > 0) * extra[:, None], odd


def _table(rows: list[dict[str, Any]], value: str, ids: list[str], hours: np.ndarray) -> np.ndarray:
    out = np.full((len(hours), len(ids)), np.nan)
    columns = {entity: i for i, entity in enumerate(ids)}
    for row in rows:
        if row["entity_id"] in columns and row[value] is not None:
            out[(row["hour_start"] - hours[0]) // HOUR_S, columns[row["entity_id"]]] = row[value]
    return out


def _running(rows: list[dict[str, Any]], ids: list[str], hours: np.ndarray) -> np.ndarray:
    """Share of each hour a unit ran: the hour's state, or half when it switched within it."""
    out = np.zeros((len(hours), len(ids)))
    columns = {entity: i for i, entity in enumerate(ids)}
    before: dict[str, str] = {}
    for row in rows:
        entity, last = row["entity_id"], row["txt_last"]
        if entity in columns:
            switched = row["txt_changes"] > 0 or before.get(entity, last) != last
            out[(row["hour_start"] - hours[0]) // HOUR_S, columns[entity]] = 0.5 if switched else float(last == "on")
            before[entity] = last
    return out


def _cooling(rows: list[dict[str, Any]], ids: list[str], hours: np.ndarray) -> np.ndarray:
    out = np.zeros((len(hours), len(ids)), dtype=bool)
    columns = {entity: i for i, entity in enumerate(ids)}
    for row in rows:
        if row["entity_id"] in columns:
            out[(row["hour_start"] - hours[0]) // HOUR_S, columns[row["entity_id"]]] = row["txt_last"] in ("Cool", "Dry")
    return out

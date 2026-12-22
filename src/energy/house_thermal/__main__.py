"""Fit the thermal model: ``python -m src.energy.house_thermal``.

Reads the geometry file, the private settings and the recorded data, writes
``house_thermal.json`` and ``house_thermal.html`` next to them. Exit code 0 when it was
written, 2 when an input could not be used.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

from src._atomic_json import atomic_write_bytes, write_json_atomic
from src.energy.house_thermal.assumptions import described, values
from src.energy.house_thermal.fit import Problem, fit
from src.energy.house_thermal.network import build_network
from src.energy.house_thermal.page import render_page
from src.energy.house_thermal.recordings import HOUR_S, read_recordings
from src.energy.house_thermal.report import REFERENCE_H, build_report
from src.energy.house_thermal.settings import load_settings
from src.energy.house_thermal.weather import (
    ac_efficiency,
    boundary_temperatures,
    update_weather_file,
    weather_for,
)
from src.local_time import HOME_TZ
from src.location_config import load_location_config

logger = logging.getLogger(__name__)

_REPO = Path(__file__).resolve().parents[3]
# Gitignored, so the results of a real home cannot reach the public repo.
_PRIVATE = _REPO / "_local"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Fit, report and log one line per room."""
    parser = argparse.ArgumentParser(prog="python -m src.energy.house_thermal", description=__doc__.split("\n")[0])
    parser.add_argument("--folder", type=Path, default=_PRIVATE / "house_model",
                        help="holds house_geometry.json and thermal.json; the results go there too")
    folder = parser.parse_args(argv).folder.resolve()
    if folder.is_relative_to(_REPO) and not folder.is_relative_to(_PRIVATE):
        logger.error("❌ %s is inside the repo but not in _local/, so the results could be committed.", folder)
        return 2
    try:
        report = _run(folder)
    except (OSError, ValueError) as err:
        logger.error("❌ %s", err)
        return 2
    write_json_atomic(folder / "house_thermal.json", report)
    atomic_write_bytes(folder / "house_thermal.html", render_page(report).encode("utf-8"))
    for room in report["rooms"]:
        error = room["accuracy"]
        logger.info("ℹ️ %s loses %d W (%d to %d); held-out error %s", room["id"], room["loss_w"], room["loss_low_w"],
                    room["loss_high_w"], f"{error['held_out_rmse_c']} °C" if error else "not measured, no sensor")
    logger.info("✅ Wrote house_thermal.json and house_thermal.html to %s", folder)
    return 0


def _run(folder: Path) -> dict[str, Any]:
    geometry = json.loads((folder / "house_geometry.json").read_text(encoding="utf-8"))
    settings = load_settings(folder / "thermal.json", {room["id"] for room in geometry["rooms"]})
    assumed = values(settings.assumptions)
    location = load_location_config()
    if location is None:
        raise ValueError("No home location in config/location.json, so there is no weather to use.")
    since = int(datetime.combine(settings.fit_from, datetime.min.time(), HOME_TZ).timestamp())
    # The newest whole hour; the one in progress has no rollup yet.
    until = int(time.time()) // HOUR_S * HOUR_S - HOUR_S
    if until - since < 2 * REFERENCE_H * HOUR_S:
        raise ValueError(f"fit_from leaves under {2 * REFERENCE_H // 24} days of recordings; use an earlier date.")
    recordings = read_recordings(settings.units, since, until)
    weather = weather_for(update_weather_file(folder / "weather.json", location), recordings.hours, location)
    problem = Problem(
        network=build_network(geometry, assumed),
        sensed=[unit.room for unit in settings.units],
        recordings=recordings,
        weather=weather,
        boundaries=boundary_temperatures(weather, assumed["neighbour_c"]),
        efficiency=ac_efficiency(weather.outdoor, assumed),
    )
    return {**build_report(fit(problem), settings.units), "assumptions": described(assumed)}


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())

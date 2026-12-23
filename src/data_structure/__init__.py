"""The SQLite databases Settings > Data structure shows.

One row per database this app writes at runtime. Each path is read from the
module that writes the file, at call time, so the viewer opens the same file as
the writer under every env override. The reading itself is the vendored
``schema_routes.py`` beside this file: structure only, never a row, nothing
written.
"""

from __future__ import annotations

from pathlib import Path
from typing import List

from src import telemetry
from src.data_structure.schema_routes import SchemaDatabase
from src.devices.car import tesla_history
from src.energy.meters import energy_history
from src.network import network_history, network_survey
from src.runtime_data import runtime_db_path


def usage_db_path() -> Path:
    """The usage log's file; ``USAGE_LOG_DB_PATH`` keeps test boots off the real one."""
    # term-app-exempt: the runtime-data folder slug every store here resolves its file under
    return runtime_db_path("home-automation", "usage.sqlite3", env_var="USAGE_LOG_DB_PATH")


def databases() -> List[SchemaDatabase]:
    """Every database, in the order its row shows."""
    return [
        SchemaDatabase("energy", "Energy history", energy_history.DEFAULT_DB_PATH),
        SchemaDatabase("telemetry", "Activity and readings", telemetry.DEFAULT_DB_PATH),
        SchemaDatabase("network", "Network history", network_history.DEFAULT_DB_PATH),
        SchemaDatabase("survey", "Wi-Fi survey", network_survey.DEFAULT_DB_PATH),
        SchemaDatabase("tesla", "Tesla history", tesla_history.DEFAULT_DB_PATH),
        SchemaDatabase("usage", "Usage log", usage_db_path()),
    ]

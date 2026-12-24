"""The car's trip trail: located points from the car and the household's phones.

Points live in ``trail_points`` in the Tesla store
(:mod:`src.devices.car.tesla_history`), one row per device and second:

* ``car`` — each read of the car that carried a position, with its speed and
  gear. The sampler stores these from reads it makes anyway, so they cost no
  extra Fleet API request. They give a coarse route of every drive.
* a phone — an OwnTracks location the phone posted to the ingest route over
  the tailnet (``app/webapp/routers/car/trail.py``). A phone only counts when
  it is declared in the gitignored ``config/car_trail.json`` (device id →
  person label) and signs in with its own secret from ``.env``
  (``CAR_TRAIL_SECRET_<ID>``).

A point outside every drive is kept but never drawn as a route.
:mod:`src.devices.car.drive_route` matches the points of a drive's window to
the drive. Coordinates and labels are personal data: never logged, and served
only to a signed-in client.

UI-free; shared by the sampler, the ingest route and the read API.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from dotenv import load_dotenv

from src.devices.car.tesla_client import TeslaPosition, TeslaSample
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

CAR_DEVICE = "car"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "car_trail.json"
# A device id is also the OwnTracks user name and part of its .env key, so it
# stays short and plain.
_DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_SECRET_ENV_PREFIX = "CAR_TRAIL_SECRET_"


@dataclass(frozen=True)
class TrailPoint:
    """One located point. Personal data: kept out of logs."""

    device: str
    ts: int
    lat: float
    lon: float
    speed_kmh: Optional[float] = None
    accuracy_m: Optional[float] = None
    gear: Optional[str] = None

    def __repr__(self) -> str:  # a logged point must not carry coordinates
        return f"TrailPoint(device={self.device!r}, ts={self.ts})"


@dataclass(frozen=True)
class TrailDevice:
    """A phone declared in the config; ``label`` names the person who carries it."""

    device_id: str
    label: str


def valid_device_id(device_id: str) -> bool:
    return bool(_DEVICE_ID_RE.match(device_id)) and device_id != CAR_DEVICE


def load_devices(path: Optional[Path] = None) -> Dict[str, TrailDevice]:
    """The declared phones by id; a missing or unreadable config declares none.

    An entry with an id that is not plain (or is ``car``) is skipped and logged,
    so a typo cannot turn into a device that matches nothing.
    """
    target = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("⚠️ Car trail config unreadable (%s): no phone is accepted", type(exc).__name__)
        return {}
    devices: Dict[str, TrailDevice] = {}
    entries = raw.get("devices") if isinstance(raw, dict) else None
    for device_id, entry in (entries or {}).items():
        if not isinstance(device_id, str) or not valid_device_id(device_id):
            logger.warning("⚠️ Car trail config: skipped a device whose id is not lowercase letters, digits and -")
            continue
        label = entry.get("label") if isinstance(entry, dict) else None
        devices[device_id] = TrailDevice(device_id, str(label).strip() if label else device_id)
    return devices


def secret_env_key(device_id: str) -> str:
    """The ``.env`` key that holds a phone's secret: ``phone-a`` → ``CAR_TRAIL_SECRET_PHONE_A``."""
    return _SECRET_ENV_PREFIX + device_id.upper().replace("-", "_")


def device_secret(device_id: str) -> str:
    """A phone's secret from ``.env``, empty when none is set (the phone is then refused)."""
    load_dotenv(override=True)
    return (os.getenv(secret_env_key(device_id)) or "").strip()


def device_labels(path: Optional[Path] = None) -> Dict[str, str]:
    """Every device's display label, the car's included."""
    labels = {d.device_id: d.label for d in load_devices(path).values()}
    labels[CAR_DEVICE] = "Car"
    return labels


# ------------------------------------------------------------------ store
def ensure_table(conn: sqlite3.Connection) -> None:
    """Create ``trail_points`` (idempotent); called from the store's ``init_db``."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trail_points (
            device TEXT NOT NULL,
            ts INTEGER NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            speed_kmh REAL,
            accuracy_m REAL,
            gear TEXT,
            PRIMARY KEY (device, ts)
        );
        CREATE INDEX IF NOT EXISTS trail_points_ts ON trail_points (ts);
        """
    )


def record_points(conn: sqlite3.Connection, points: Iterable[TrailPoint]) -> int:
    """Store points; a second point from one device in the same second is ignored.

    A phone that resends a queued point (OwnTracks does after a lost
    connection) therefore stores it once.
    """
    rows = [(p.device, p.ts, p.lat, p.lon, p.speed_kmh, p.accuracy_m, p.gear) for p in points]
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO trail_points (device, ts, lat, lon, speed_kmh, accuracy_m, gear)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn.total_changes - before


def car_point(position: TeslaPosition, sample: TeslaSample) -> TrailPoint:
    """The car's own point from one read: its position, speed and gear."""
    return TrailPoint(device=CAR_DEVICE, ts=position.ts, lat=position.lat, lon=position.lon,
                      speed_kmh=sample.speed_kmh, gear=sample.shift_state)


def points_between(conn: sqlite3.Connection, start_ts: int, end_ts: int) -> List[TrailPoint]:
    """Every device's points from ``start_ts`` to ``end_ts`` inclusive, oldest first."""
    rows = conn.execute(
        "SELECT device, ts, lat, lon, speed_kmh, accuracy_m, gear FROM trail_points"
        " WHERE ts >= ? AND ts <= ? ORDER BY ts, device",
        (start_ts, end_ts),
    ).fetchall()
    return [TrailPoint(r["device"], r["ts"], r["lat"], r["lon"], r["speed_kmh"], r["accuracy_m"], r["gear"])
            for r in rows]

"""Local Tesla history store (SQLite): samples, drives and charging sessions.

Lives in the fleet runtime-data folder (``tesla_history.sqlite3``;
``TESLA_HISTORY_DB_PATH`` overrides it) through the shared WAL helper.

Nothing in it is ever deleted: the savings view needs the whole history.

* ``samples`` — every read of an awake car.
* ``drives`` / ``charging_sessions`` — built from the samples by
  :func:`build_sessions` (a few rows a day). The weekly and monthly figures are grouped from these on read, so there is no rollup
  table to keep in sync.
* ``status`` — one row: the last connectivity state seen and when, so any
  process (not just the sampler's) can show "asleep" and "last seen".
* ``charger_readings`` — the home charger's session counter while it delivers
  energy (:mod:`src.devices.car.charger_sessions`), so a charge can be priced
  for each hour it ran.

* ``position`` — one row: the last known position, overwritten by each read
  that has one.
* ``trail_points`` — the located points of the car's reads and of the
  household's phones (:mod:`src.devices.car.trail`), from which a drive's
  route, stops and speed are read (:mod:`src.devices.car.drive_route`).

A sample carries an ``at_home`` flag and, for a parked read only, the name of
the place (:mod:`src.devices.car.trip_places`). A drive keeps the names of its
two ends and ``anchor_ts``, the parked read it started from, which opens the
window its route points are taken from.

Drive energy is estimated from the battery-% drop times the usable capacity
(a setting, default 60 for a Model Y RWD) — an estimate, not a
meter. Charging energy is the home charger's session counter
(:mod:`src.devices.car.charger_sessions`) where it saw the charge, and otherwise
the car's own ``charge_energy_added``; :func:`merge_charging` picks one of them
so no charge counts twice.

UI-free: shared by the sampler and the API.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, ContextManager, Dict, Iterable, List, Mapping, Optional, Tuple

from src._sqlite import connect as _sqlite_connect
from src.devices.car import drive_route, trail, trip_places
from src.devices.car.tesla_budget import DEFAULT_DB_PATH
from src.devices.car.tesla_client import TeslaPosition, TeslaSample, at_home
from src.devices.car.tesla_settings import load_tesla_settings
from src.devices.car.trip_places import HOME_LABEL
from src.local_time import HOME_TZ

logger = logging.getLogger(__name__)

# A silence longer than this closes a charging run at its last charging read.
# Generous on purpose: while charging the car is read every 2 min, but a Tesla
# outage backs off up to 30 min and a tray restart adds more, and splitting one
# overnight charge in two is worse than a late close. A real new session is
# caught sooner by ``charge_energy_added`` restarting from a lower value.
_SESSION_GAP_S = 3 * 3600
# Odometer growth below this between two parked reads is GPS/rounding noise,
# not a drive the poll cadence missed.
_MIN_DRIVE_KM = 0.2
# A drive's end is seen by the parked read next to it. When that read and its
# neighbour on the driving side are further apart than this, the car could have
# stopped elsewhere in between, so the place is "about".
_PLACE_GAP_S = 15 * 60
#: The tables that hold built sessions; a table name cannot be a bound parameter.
_SESSION_TABLES = ("drives", "charging_sessions")


@dataclass(frozen=True)
class TeslaHistoryConfig:
    """Store knobs, from Settings."""

    usable_kwh: float = 60.0


def load_history_config() -> TeslaHistoryConfig:
    return TeslaHistoryConfig(usable_kwh=load_tesla_settings().usable_kwh)


@dataclass(frozen=True)
class Drive:
    start_ts: int
    end_ts: int
    km: float
    start_pct: Optional[float]
    end_pct: Optional[float]
    energy_kwh: Optional[float]
    # ``None`` is "unknown": no position was read at that end.
    start_place: Optional[str] = None
    end_place: Optional[str] = None
    start_about: bool = False
    end_about: bool = False
    # The parked read the drive started from; ``None`` on a drive stored before it was kept.
    anchor_ts: Optional[int] = None


@dataclass(frozen=True)
class ChargingSession:
    start_ts: int
    end_ts: int
    kwh_added: Optional[float]
    peak_kw: Optional[float]
    start_pct: Optional[float]
    end_pct: Optional[float]
    location: str  # home | away | unknown
    source: str = "car"
    # Whether it was at a Supercharger; ``None`` when the car did not say.
    supercharger: Optional[bool] = None


# --------------------------------------------------------------- connection
def connect_store(path: Optional[Path] = None) -> ContextManager[sqlite3.Connection]:
    """The store's connection, shared with :mod:`src.devices.car.charger_sessions`."""
    return _sqlite_connect(DEFAULT_DB_PATH, path)


def init_db(path: Optional[Path] = None) -> None:
    """Create the tables if they do not exist (idempotent)."""
    with connect_store(path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS samples (
                ts INTEGER PRIMARY KEY,
                battery_pct REAL,
                range_km REAL,
                charging_state TEXT,
                charger_power_kw REAL,
                charge_energy_added_kwh REAL,
                odometer_km REAL,
                shift_state TEXT,
                speed_kmh REAL,
                at_home INTEGER
            );
            CREATE TABLE IF NOT EXISTS drives (
                start_ts INTEGER PRIMARY KEY,
                end_ts INTEGER NOT NULL,
                km REAL NOT NULL,
                start_pct REAL,
                end_pct REAL,
                energy_kwh REAL
            );
            CREATE TABLE IF NOT EXISTS status (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                state TEXT NOT NULL,
                checked_at INTEGER NOT NULL,
                error TEXT
            );
            CREATE TABLE IF NOT EXISTS position (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                ts INTEGER NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                at_home INTEGER
            );
            CREATE TABLE IF NOT EXISTS charger_readings (
                ts INTEGER PRIMARY KEY,
                session_kwh REAL NOT NULL,
                power_w REAL
            );
            """
        )
        _ensure_charging_table(conn)
        _ensure_added_columns(conn)
        trail.ensure_table(conn)


#: Columns added to tables an older store already has.
_ADDED_COLUMNS = {
    "samples": {"place": "TEXT", "supercharger": "INTEGER"},
    "charging_sessions": {"supercharger": "INTEGER"},
    "drives": {
        "start_place": "TEXT", "end_place": "TEXT",
        "start_about": "INTEGER NOT NULL DEFAULT 0", "end_about": "INTEGER NOT NULL DEFAULT 0",
        "anchor_ts": "INTEGER",
    },
}


def _ensure_added_columns(conn: sqlite3.Connection) -> None:
    for table, columns in _ADDED_COLUMNS.items():
        # security-exempt: the table names come from the _ADDED_COLUMNS literal; identifiers cannot be bound
        have = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for column, decl in columns.items():
            if column in have:
                continue
            try:
                # security-exempt: names and types come from the _ADDED_COLUMNS literal; identifiers cannot be bound
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            except sqlite3.OperationalError as exc:
                # The sampler and a request can both find the column missing.
                if "duplicate column" not in str(exc):
                    raise
                continue
            logger.info("💾 Tesla store: added %s.%s", table, column)
    conn.commit()


_CHARGING_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS charging_sessions (
        start_ts INTEGER NOT NULL,
        end_ts INTEGER NOT NULL,
        kwh_added REAL,
        peak_kw REAL,
        start_pct REAL,
        end_pct REAL,
        location TEXT NOT NULL CHECK (location IN ('home', 'away', 'unknown')),
        source TEXT NOT NULL DEFAULT 'car' CHECK (source IN ('car', 'charger')),
        PRIMARY KEY (start_ts, source)
    );
"""


def _ensure_charging_table(conn: sqlite3.Connection) -> None:
    """Create ``charging_sessions``, or rebuild one keyed by start time alone.

    The car and the charger can both open a session in the same second, so the
    key includes the source. SQLite cannot change a key in place: the rows are
    copied into a new table in one transaction.
    """
    keyed = {row["name"] for row in conn.execute("PRAGMA table_info(charging_sessions)") if row["pk"]}
    if keyed != {"start_ts"}:
        conn.executescript(_CHARGING_TABLE_SQL)
        return
    try:
        conn.executescript(
            "BEGIN IMMEDIATE;"
            "ALTER TABLE charging_sessions RENAME TO charging_sessions_by_start;"
            + _CHARGING_TABLE_SQL
            + "INSERT INTO charging_sessions SELECT start_ts, end_ts, kwh_added, peak_kw,"
              " start_pct, end_pct, location, source FROM charging_sessions_by_start;"
              "DROP TABLE charging_sessions_by_start;"
              "COMMIT;"
        )
    except sqlite3.Error:
        if conn.in_transaction:
            conn.rollback()
        raise
    logger.info("💾 Tesla store: charging sessions are now keyed by start and source")


# ------------------------------------------------------------------ writes
def record_sample(sample: TeslaSample, path: Optional[Path] = None, *,
                  place: Optional[str] = None) -> None:
    """Store a read; ``place`` names where the car was and is kept only if it was parked."""
    row = sample.to_dict()
    row["place"] = None if sample.driving else place
    row["at_home"] = None if sample.at_home is None else int(sample.at_home)
    with connect_store(path) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO samples
               (ts, battery_pct, range_km, charging_state, charger_power_kw,
                charge_energy_added_kwh, odometer_km, shift_state, speed_kmh, at_home, place,
                supercharger)
               VALUES (:ts, :battery_pct, :range_km, :charging_state, :charger_power_kw,
                       :charge_energy_added_kwh, :odometer_km, :shift_state, :speed_kmh, :at_home, :place,
                       :supercharger)""",
            row,
        )
        conn.commit()


def record_status(state: str, error: Optional[str] = None, *, ts: Optional[int] = None,
                  path: Optional[Path] = None) -> None:
    with connect_store(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO status (id, state, checked_at, error) VALUES (1, ?, ?, ?)",
            (state, int(ts if ts is not None else time.time()), error),
        )
        conn.commit()


def record_position(position: TeslaPosition, path: Optional[Path] = None) -> None:
    """Replace the last known position."""
    with connect_store(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO position (id, ts, lat, lon, at_home) VALUES (1, ?, ?, ?, ?)",
            (position.ts, position.lat, position.lon,
             None if position.at_home is None else int(position.at_home)),
        )
        conn.commit()


# -------------------------------------------------------- session building
def _row_to_sample(row: sqlite3.Row) -> TeslaSample:
    at_home, supercharger = row["at_home"], row["supercharger"]
    return TeslaSample(
        ts=row["ts"],
        battery_pct=row["battery_pct"],
        range_km=row["range_km"],
        charging_state=row["charging_state"],
        charger_power_kw=row["charger_power_kw"],
        charge_energy_added_kwh=row["charge_energy_added_kwh"],
        odometer_km=row["odometer_km"],
        shift_state=row["shift_state"],
        speed_kmh=row["speed_kmh"],
        at_home=None if at_home is None else bool(at_home),
        supercharger=None if supercharger is None else bool(supercharger),
    )


def _drive_between(start: TeslaSample, end: TeslaSample, start_ts: int,
                   usable_kwh: float) -> Optional[Drive]:
    if start.odometer_km is None or end.odometer_km is None:
        return None
    km = round(end.odometer_km - start.odometer_km, 2)
    if km < _MIN_DRIVE_KM:
        return None
    energy = None
    if start.battery_pct is not None and end.battery_pct is not None:
        energy = round(max(0.0, start.battery_pct - end.battery_pct) / 100.0 * usable_kwh, 2)
    return Drive(start_ts=start_ts, end_ts=end.ts, km=km, start_pct=start.battery_pct,
                 end_pct=end.battery_pct, energy_kwh=energy, anchor_ts=start.ts)


def _place_at(sample: TeslaSample, places: Mapping[int, str]) -> Optional[str]:
    """Where a parked read was, from its stored name or its home flag; ``None`` when unknown."""
    return places.get(sample.ts) or (HOME_LABEL if sample.at_home else None)


#: A parked read with a place: its odometer and the place's name.
_Placed = Tuple[float, str]


def _settled_start(anchor: TeslaSample, placed: Optional[_Placed]) -> Optional[str]:
    """The start place when the car has not moved since a parked read that had one.

    Everything between that read and the drive's first driving read belongs to
    this drive, so the drive left from that place: no "about".
    """
    if placed is None or anchor.odometer_km is None:
        return None
    odometer, place = placed
    return place if abs(anchor.odometer_km - odometer) < _MIN_DRIVE_KM else None


def _with_places(drive: Drive, anchor: TeslaSample, before_closer: TeslaSample, closer: TeslaSample,
                 places: Mapping[int, str], placed: Optional[_Placed]) -> Drive:
    """The drive with both ends named, "about" where the reads around an end are far apart.

    The start is the place of the last parked read with one, while the odometer
    has not moved since; the end is "about" when the read that closed the
    drive came long after the last read while driving.
    """
    settled = _settled_start(anchor, placed)
    start = settled or _place_at(anchor, places)
    end = _place_at(closer, places)
    return replace(
        drive,
        start_place=start,
        end_place=end,
        start_about=start is not None and settled is None,
        end_about=end is not None and closer.ts - before_closer.ts > _PLACE_GAP_S,
    )


def _build_drives(samples: List[TeslaSample], usable_kwh: float, places: Mapping[int, str],
                  placed: Optional[_Placed] = None) -> List[Drive]:
    """Drives between consecutive parked reads.

    A drive is whatever moved the odometer between two parked samples: a run
    of driving samples in between, or none at all when the poll cadence missed
    a short trip. It starts at the first driving sample (or the earlier parked
    read when none was seen) and is complete only once a parked read closes it.
    ``placed`` is the last parked read with a place before ``samples``.
    """
    drives: List[Drive] = []
    anchor: Optional[TeslaSample] = None
    first_driving: Optional[TeslaSample] = None
    last_driving: Optional[TeslaSample] = None
    for sample in samples:
        if sample.driving:
            first_driving, last_driving = first_driving or sample, sample
            continue
        if anchor is not None:
            start_ts = first_driving.ts if first_driving is not None else anchor.ts
            drive = _drive_between(anchor, sample, start_ts, usable_kwh)
            if drive is not None:
                drives.append(_with_places(drive, anchor, last_driving or anchor, sample, places, placed))
        place = _place_at(sample, places)
        if place is not None and sample.odometer_km is not None:
            placed = (sample.odometer_km, place)
        anchor, first_driving, last_driving = sample, None, None
    return drives


def _session_from_run(run: List[TeslaSample], closer: TeslaSample) -> ChargingSession:
    energies = [s.charge_energy_added_kwh for s in (*run, closer) if s.charge_energy_added_kwh is not None]
    powers = [s.charger_power_kw for s in run if s.charger_power_kw is not None]
    homes = {s.at_home for s in run if s.at_home is not None}
    chargers = {s.supercharger for s in run if s.supercharger is not None}
    location = "home" if True in homes else ("away" if homes == {False} else "unknown")
    return ChargingSession(
        start_ts=run[0].ts,
        end_ts=closer.ts,
        kwh_added=round(max(energies), 2) if energies else None,
        peak_kw=max(powers) if powers else None,
        start_pct=run[0].battery_pct,
        end_pct=closer.battery_pct,
        location=location,
        supercharger=(True in chargers) if chargers else None,
    )


def _energy_restarted(prev: TeslaSample, cur: TeslaSample) -> bool:
    """True when the per-session energy counter went backwards: a new session began."""
    if not (prev.charging and cur.charging):
        return False
    if prev.charge_energy_added_kwh is None or cur.charge_energy_added_kwh is None:
        return False
    return cur.charge_energy_added_kwh < prev.charge_energy_added_kwh


def _build_charging(samples: List[TeslaSample]) -> List[ChargingSession]:
    """Charging sessions: runs of charging samples, closed by the next non-charging read.

    ``charge_energy_added`` is cumulative within a session, so the session's
    energy is its largest value, the closing read (``Complete``/``Stopped``)
    included because it carries the final figure. A silence longer than
    :data:`_SESSION_GAP_S`, or the counter restarting lower, closes a run at
    its last charging read.
    """
    sessions: List[ChargingSession] = []
    run: List[TeslaSample] = []
    for sample in samples:
        if run and (sample.ts - run[-1].ts > _SESSION_GAP_S or _energy_restarted(run[-1], sample)):
            sessions.append(_session_from_run(run, run[-1]))
            run = []
        if sample.charging:
            run.append(sample)
        elif run:
            sessions.append(_session_from_run(run, sample))
            run = []
    return sessions


def build_sessions(samples: Iterable[TeslaSample], usable_kwh: float,
                   places: Optional[Mapping[int, str]] = None,
                   placed: Optional[_Placed] = None) -> Tuple[List[Drive], List[ChargingSession]]:
    """Completed drives and charging sessions from samples (pure).

    ``places`` names the place of a parked read, by its ``ts``; ``placed`` is
    the odometer and place of the last parked read with one before them.
    """
    ordered = sorted(samples, key=lambda s: s.ts)
    return _build_drives(ordered, usable_kwh, places or {}, placed), _build_charging(ordered)


def _last_session_end(conn: sqlite3.Connection, table: str) -> int:
    """The ``end_ts`` of the car's latest row in a session table, 0 when it has none."""
    if table not in _SESSION_TABLES:
        raise ValueError(f"not a session table: {table!r}")
    # The charger's rows end on their own clock and must not move the car's scan.
    where = " WHERE source = 'car'" if table == "charging_sessions" else ""
    # security-exempt: the table is held to _SESSION_TABLES above, the filter is one of two literals
    return conn.execute(f"SELECT COALESCE(MAX(end_ts), 0) FROM {table}{where}").fetchone()[0]  # noqa: S608 — allow-listed table


def refresh_sessions(config: TeslaHistoryConfig, path: Optional[Path] = None) -> None:
    """Store the sessions completed since the last stored one (idempotent).

    Each kind is scanned from the end of its latest stored row, so a
    stored stretch is never scanned again. A drive is anchored
    by the parked read that closed it, so its scan includes that read. A
    charging session may instead be closed at its own last charging read (a
    silence or a counter restart), so its scan starts strictly after the end:
    re-reading that sample would store it again as a one-sample session.
    """
    with connect_store(path) as conn:
        def rows_since(table: str, *, inclusive: bool) -> List[sqlite3.Row]:
            since = _last_session_end(conn, table)
            bound = ">=" if inclusive else ">"
            # security-exempt: the only interpolated part is the operator, one of the two literals above
            return conn.execute(f"SELECT * FROM samples WHERE ts {bound} ? ORDER BY ts", (since,)).fetchall()  # noqa: S608 — fixed operator

        rows = rows_since("drives", inclusive=True)
        places = {r["ts"]: r["place"] for r in rows if r["place"]}
        drives, _ = build_sessions(map(_row_to_sample, rows), config.usable_kwh, places,
                                   _placed_before(conn, rows[0]["ts"]) if rows else None)
        _, sessions = build_sessions(
            map(_row_to_sample, rows_since("charging_sessions", inclusive=False)), config.usable_kwh)
        conn.executemany(
            "INSERT OR REPLACE INTO drives (start_ts, end_ts, km, start_pct, end_pct, energy_kwh,"
            " start_place, end_place, start_about, end_about, anchor_ts) VALUES (:start_ts, :end_ts, :km,"
            " :start_pct, :end_pct, :energy_kwh, :start_place, :end_place, :start_about, :end_about,"
            " :anchor_ts)",
            [asdict(d) for d in drives],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO charging_sessions (start_ts, end_ts, kwh_added, peak_kw, start_pct,"
            " end_pct, location, source, supercharger) VALUES (:start_ts, :end_ts, :kwh_added, :peak_kw,"
            " :start_pct, :end_pct, :location, :source, :supercharger)",
            [asdict(s) for s in sessions],
        )
        conn.commit()


def _placed_before(conn: sqlite3.Connection, ts: int) -> Optional[_Placed]:
    """The odometer and place of the last parked read with a place before ``ts``."""
    row = conn.execute(
        "SELECT odometer_km, place FROM samples WHERE ts < ? AND place IS NOT NULL"
        " AND odometer_km IS NOT NULL ORDER BY ts DESC LIMIT 1",
        (ts,),
    ).fetchone()
    return (row["odometer_km"], row["place"]) if row else None


def record_car_point(position: TeslaPosition, sample: TeslaSample, path: Optional[Path] = None) -> None:
    """Keep a read's position, speed and gear as one of the car's trail points."""
    with connect_store(path) as conn:
        trail.record_points(conn, [trail.car_point(position, sample)])


def record_trail_points(points: Iterable[trail.TrailPoint], path: Optional[Path] = None) -> int:
    """Store points a phone sent; returns how many were new.

    The ingest can run before the sampler ever opened the store, so the table
    is made here too.
    """
    with connect_store(path) as conn:
        trail.ensure_table(conn)
        return trail.record_points(conn, points)


# ------------------------------------------------------------------- reads
def latest(path: Optional[Path] = None) -> Dict[str, Any]:
    """The last stored sample and the last connectivity state seen."""
    with connect_store(path) as conn:
        sample = conn.execute("SELECT * FROM samples ORDER BY ts DESC LIMIT 1").fetchone()
        status = conn.execute("SELECT state, checked_at, error FROM status WHERE id = 1").fetchone()
    latest_sample = _row_to_sample(sample) if sample else None
    return {
        "sample": {**latest_sample.to_dict(), "charging": latest_sample.charging} if latest_sample else None,
        "state": status["state"] if status else None,
        "checked_at": status["checked_at"] if status else None,
        "error": status["error"] if status else None,
    }


def last_position(path: Optional[Path] = None) -> Optional[TeslaPosition]:
    """The last known position, or ``None`` before the first read that had one."""
    with connect_store(path) as conn:
        row = conn.execute("SELECT ts, lat, lon, at_home FROM position WHERE id = 1").fetchone()
    if row is None:
        return None
    at_home = row["at_home"]
    return TeslaPosition(ts=row["ts"], lat=row["lat"], lon=row["lon"],
                         at_home=None if at_home is None else bool(at_home))


def _same_charge(charger: Dict[str, Any], car: Dict[str, Any]) -> bool:
    """Whether the car's session is the charge the charger measured."""
    return (
        car["location"] != "away"
        and car["start_ts"] <= charger["end_ts"]
        and car["end_ts"] >= charger["start_ts"]
    )


def merge_charging(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    """One entry per charge, oldest first: the charger's figures win over the car's (pure).

    The car's sessions at home that overlap a charger session are the same
    energy measured twice, so they are dropped. They still give the charger's
    entry the battery % at each end, and the kWh when the charger had none.
    """
    ordered = sorted((dict(r) for r in rows), key=lambda r: r["start_ts"])
    chargers = [r for r in ordered if r["source"] == "charger"]
    cars = [r for r in ordered if r["source"] != "charger"]
    for charger in chargers:
        same = [car for car in cars if _same_charge(charger, car)]
        if not same:
            continue
        cars = [car for car in cars if car not in same]
        charger["start_pct"], charger["end_pct"] = same[0]["start_pct"], same[-1]["end_pct"]
        energies = [car["kwh_added"] for car in same if car["kwh_added"] is not None]
        if charger["kwh_added"] is None and energies:
            charger["kwh_added"] = round(sum(energies), 2)
    return sorted([*chargers, *cars], key=lambda r: r["start_ts"])


def _route_of(conn: sqlite3.Connection, drive: sqlite3.Row) -> drive_route.DriveRoute:
    start = drive["anchor_ts"] if drive["anchor_ts"] is not None else drive["start_ts"]
    return drive_route.build_route(trail.points_between(conn, start, drive["end_ts"]), drive["km"])


def _drive_dict(conn: sqlite3.Connection, row: sqlite3.Row, labels: Mapping[str, str]) -> Dict[str, Any]:
    """A drive for the history sheet: its row, plus its route's stops, speeds and recorder."""
    out = {**dict(row), "start_about": bool(row["start_about"]), "end_about": bool(row["end_about"])}
    out["route"] = drive_route.summary(_route_of(conn, row), labels)
    return out


def drive_route_detail(start_ts: int, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """One drive with its route: each device's points, the stops and the speeds.

    ``None`` when no drive starts at ``start_ts``. A phone that was not aboard
    is listed, with its points, but ``shown`` is false.
    """
    labels = trail.device_labels()
    with connect_store(path) as conn:
        row = conn.execute("SELECT * FROM drives WHERE start_ts = ?", (start_ts,)).fetchone()
        if row is None:
            return None
        route = _route_of(conn, row)
        drive = _drive_dict(conn, row, labels)
    shown = set(route.recorded_by)
    return {
        "drive": drive,
        "trails": [
            {
                "device": t.device,
                "label": labels.get(t.device, t.device),
                "aboard": t.aboard,
                "shown": t.device in shown,
                "points": [[p.ts, p.lat, p.lon, p.speed_kmh] for p in t.points],
            }
            for t in route.trails
        ],
        "stops": [{**asdict(s), "place": _stop_place(s)} for s in route.stops],
        "top_kmh": route.top_kmh,
        "avg_kmh": route.avg_kmh,
    }


def _stop_place(stop: drive_route.Stop) -> Optional[str]:
    """A stop's place name, found the way a parked read's is (on this machine)."""
    return trip_places.place_label(TeslaPosition(ts=stop.start_ts, lat=stop.lat, lon=stop.lon,
                                                 at_home=at_home(stop.lat, stop.lon)))


def recent_sessions(limit: int = 20, path: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    labels = trail.device_labels()
    with connect_store(path) as conn:
        drives = conn.execute("SELECT * FROM drives ORDER BY start_ts DESC LIMIT ?", (limit,)).fetchall()
        charges = merge_charging(conn.execute("SELECT * FROM charging_sessions").fetchall())
        out = [_drive_dict(conn, r, labels) for r in drives]
    return {"drives": out, "charging": charges[::-1][:limit]}


def _bucket_start(ts: int, period: str) -> datetime:
    local = datetime.fromtimestamp(ts, HOME_TZ)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return day
    if period == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1)


def history(period: str, path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Per-week or per-month km, drive energy and charged energy (oldest first).

    Buckets are Europe/Madrid calendar weeks (Monday start) or months, keyed by
    each drive's or session's start. ``kwh_per_100km`` is ``None`` for a bucket
    with no distance or no energy estimate.
    """
    if period not in {"week", "month"}:
        raise ValueError("period must be 'week' or 'month'")
    with connect_store(path) as conn:
        drives = conn.execute("SELECT start_ts, km, energy_kwh FROM drives").fetchall()
        charges = merge_charging(conn.execute("SELECT * FROM charging_sessions").fetchall())
    return _buckets(drives, charges, period)


def day_history(day: date, path: Optional[Path] = None) -> Dict[str, Any]:
    """One Europe/Madrid day: its totals as at most one bucket, its drives and charging, oldest first.

    A drive or charge belongs to the day it started, so it counts once and a
    week's days add up to the week.
    """
    start = datetime(day.year, day.month, day.day, tzinfo=HOME_TZ)
    end = start + timedelta(days=1)  # wall-clock midnight, so a clock change gives a 23 h or 25 h day
    first, after = int(start.timestamp()), int(end.timestamp())
    labels = trail.device_labels()
    with connect_store(path) as conn:
        drives = conn.execute(
            "SELECT * FROM drives WHERE start_ts >= ? AND start_ts < ? ORDER BY start_ts", (first, after),
        ).fetchall()
        # Merged before the day is cut, so a charge the car and the charger
        # began on either side of midnight is still counted once.
        merged = merge_charging(conn.execute("SELECT * FROM charging_sessions").fetchall())
        rows = [_drive_dict(conn, r, labels) for r in drives]
    charges = [c for c in merged if first <= c["start_ts"] < after]
    return {
        "buckets": _buckets(drives, charges, "day"),
        "drives": rows,
        "charging": charges,
    }


def _buckets(drives: Iterable[sqlite3.Row], charges: Iterable[Dict[str, Any]],
             period: str) -> List[Dict[str, Any]]:
    """The figures of drives and merged charges per period, oldest first."""
    buckets: Dict[datetime, Dict[str, Any]] = {}

    def bucket(ts: int) -> Dict[str, Any]:
        key = _bucket_start(ts, period)
        return buckets.setdefault(key, {
            "start": key.isoformat(), "km": 0.0, "drive_kwh": 0.0, "drives": 0,
            "charged_kwh": 0.0, "charged_home_kwh": 0.0, "charging_sessions": 0,
        })

    for row in drives:
        b = bucket(row["start_ts"])
        b["km"] += row["km"] or 0.0
        b["drive_kwh"] += row["energy_kwh"] or 0.0
        b["drives"] += 1
    for row in charges:
        b = bucket(row["start_ts"])
        b["charged_kwh"] += row["kwh_added"] or 0.0
        if row["location"] == "home":
            b["charged_home_kwh"] += row["kwh_added"] or 0.0
        b["charging_sessions"] += 1
    out = []
    for key in sorted(buckets):
        b = buckets[key]
        for field in ("km", "drive_kwh", "charged_kwh", "charged_home_kwh"):
            b[field] = round(b[field], 2)
        b["kwh_per_100km"] = round(b["drive_kwh"] / b["km"] * 100, 1) if b["km"] and b["drive_kwh"] else None
        out.append(b)
    return out

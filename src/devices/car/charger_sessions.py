"""Home charging sessions, built from the charger's own readings.

One row per plug-in in the Tesla store's ``charging_sessions`` table, with
``source = 'charger'`` and ``location = 'home'``. The row is written while the
car charges and grows with each reading, so a restart loses nothing. Each
reading of the counter while the car charges is kept in ``charger_readings``,
which says in which hours the energy was delivered.

The unit's session counter (kWh) decides where a session ends. A pause, such as
dynamic mode waiting for sun, keeps the counter and so stays one session; the
car being unplugged, or the counter restarting lower, ends it. After an app
restart nobody saw whether the car was unplugged meanwhile, so the last row is
continued only when the counter has not dropped and the silence was short.

:func:`src.devices.car.tesla_history.merge_charging` puts these rows in place of the
car's own estimate of the same charge.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.devices.car.charger_client import ChargerReading, ChargeState
from src.devices.car.tesla_history import connect_store

#: Longest silence across an app restart that still continues the last session.
_RESUME_GAP_S = 3 * 3600


@dataclass
class SessionTracker:
    """What this process has seen: the open session's start, and whether it has seen anything."""

    open_start: Optional[int] = None
    seen: bool = False


def _last_row(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT start_ts, end_ts, kwh_added FROM charging_sessions"
        " WHERE source = 'charger' ORDER BY start_ts DESC LIMIT 1"
    ).fetchone()


def _counter_dropped(row: sqlite3.Row, reading: ChargerReading) -> bool:
    return (
        row["kwh_added"] is not None
        and reading.session_kwh is not None
        and reading.session_kwh < row["kwh_added"]
    )


def _settle_open(tracker: SessionTracker, row: Optional[sqlite3.Row], reading: ChargerReading) -> None:
    """Decide whether ``row`` is the session this reading belongs to."""
    if row is None:
        tracker.open_start = None
    elif not tracker.seen and reading.ts - row["end_ts"] <= _RESUME_GAP_S:
        tracker.open_start = row["start_ts"]
    if row is not None and _counter_dropped(row, reading):
        tracker.open_start = None
    tracker.seen = True


def _start_of(reading: ChargerReading, row: Optional[sqlite3.Row]) -> int:
    """When this session began: the unit's own charging time back from now, after the last row."""
    start = reading.ts - (reading.charge_time_s or 0)
    return start if row is None else max(start, row["end_ts"] + 1)


def record_reading(tracker: SessionTracker, reading: ChargerReading, path: Optional[Path] = None) -> None:
    """Open, grow or close the current session from one reading."""
    if reading.state is ChargeState.DISCONNECTED:
        tracker.open_start, tracker.seen = None, True
        return
    if reading.state not in (ChargeState.CONNECTED, ChargeState.CHARGING):
        return  # a fault or an unknown state says nothing about the session
    charging = reading.state is ChargeState.CHARGING
    peak_kw = None if reading.power_w is None else round(reading.power_w / 1000, 2)
    with connect_store(path) as conn:
        row = _last_row(conn)
        if charging and reading.session_kwh is not None:
            conn.execute("INSERT OR REPLACE INTO charger_readings (ts, session_kwh, power_w) VALUES (?, ?, ?)",
                         (reading.ts, reading.session_kwh, reading.power_w))
        _settle_open(tracker, row, reading)
        if tracker.open_start is None:
            if not charging:
                return
            start = _start_of(reading, row)
            conn.execute(
                "INSERT INTO charging_sessions (start_ts, end_ts, kwh_added, peak_kw, location, source)"
                " VALUES (?, ?, ?, ?, 'home', 'charger')",
                (start, max(start, reading.ts), reading.session_kwh, peak_kw),
            )
            tracker.open_start = start
        else:
            # Plugged in but idle still carries the final counter, not a later end.
            conn.execute(
                "UPDATE charging_sessions SET"
                " end_ts = CASE WHEN ? THEN ? ELSE end_ts END,"
                " kwh_added = COALESCE(MAX(kwh_added, ?), kwh_added, ?),"
                " peak_kw = COALESCE(MAX(peak_kw, ?), peak_kw, ?)"
                " WHERE start_ts = ? AND source = 'charger'",
                (charging, reading.ts, reading.session_kwh, reading.session_kwh, peak_kw, peak_kw,
                 tracker.open_start),
            )
        conn.commit()

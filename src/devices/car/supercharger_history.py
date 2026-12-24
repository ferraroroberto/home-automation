"""The stored Supercharger bills, and the import that fills them.

Every price of a Supercharger charge in the savings view comes from here: what
the Tesla account was billed, never a rate or an estimate
(``docs/energy/ev-savings.md``). The import reads the whole history each time
and keeps one row per Tesla session id, so running it again adds nothing and a
bill that changed is corrected. Nothing is deleted.

The last import's outcome is stored beside the bills, so "the login lacks the
scope" and "the import failed" never read as "there were no charges".

UI-free; the sampler, ``src/list_tesla.py`` and the savings view share it.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List, Optional

from src.devices.car import tesla_auth, tesla_client, tesla_history
from src.devices.car.tesla_client import BilledSession, HistoryState
from src.pools import BACKGROUND, run_in

logger = logging.getLogger(__name__)

# Bills appear soon after a charge; a few reads a day cost a few cents a month.
_IMPORT_INTERVAL_S = 6 * 3600
#: The state before the first import.
NEVER = "never"


@dataclass(frozen=True)
class ImportStatus:
    """The last import: its outcome, when, and the bills stored so far.

    ``state`` is a :class:`HistoryState` value, or :data:`NEVER`.
    """

    state: str
    checked_at: Optional[int]
    charges: int


def _ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS supercharger_bills (
            session_id TEXT PRIMARY KEY,
            start_ts INTEGER NOT NULL,
            end_ts INTEGER NOT NULL,
            kwh REAL,
            cost REAL,
            currency TEXT
        );
        CREATE TABLE IF NOT EXISTS supercharger_import (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            state TEXT NOT NULL,
            checked_at INTEGER NOT NULL
        );
        """
    )


def _store(history: tesla_client.ChargingHistory, now: int, path: Optional[Path]) -> None:
    with tesla_history.connect_store(path) as conn:
        _ensure_tables(conn)
        conn.executemany(
            "INSERT OR REPLACE INTO supercharger_bills (session_id, start_ts, end_ts, kwh, cost, currency)"
            " VALUES (:session_id, :start_ts, :end_ts, :kwh, :cost, :currency)",
            [asdict(session) for session in history.sessions],
        )
        conn.execute(
            "INSERT OR REPLACE INTO supercharger_import (id, state, checked_at) VALUES (1, ?, ?)",
            (history.state.value, now),
        )
        conn.commit()


def load_bills(path: Optional[Path] = None) -> List[BilledSession]:
    """Every stored bill, oldest first."""
    with tesla_history.connect_store(path) as conn:
        _ensure_tables(conn)
        rows = conn.execute(
            "SELECT session_id, start_ts, end_ts, kwh, cost, currency FROM supercharger_bills ORDER BY start_ts"
        ).fetchall()
    return [BilledSession(**dict(row)) for row in rows]


def load_status(path: Optional[Path] = None) -> ImportStatus:
    with tesla_history.connect_store(path) as conn:
        _ensure_tables(conn)
        row = conn.execute("SELECT state, checked_at FROM supercharger_import WHERE id = 1").fetchone()
        charges = conn.execute("SELECT COUNT(*) FROM supercharger_bills").fetchone()[0]
    if row is None:
        return ImportStatus(NEVER, None, charges)
    return ImportStatus(row["state"], row["checked_at"], charges)


def import_due(now: Optional[float] = None, path: Optional[Path] = None) -> bool:
    """Whether to read the history again: after a while, or at once after a new login."""
    config = tesla_auth.load_app_config()
    if not tesla_auth.is_configured(config):
        return False
    status = load_status(path)
    if status.checked_at is None:
        return True
    moment = time.time() if now is None else now
    if moment - status.checked_at >= _IMPORT_INTERVAL_S:
        return True
    # A token refresh rewrites the file too, so only a missing scope looks at it.
    return (status.state == HistoryState.SCOPE_MISSING.value
            and config.tokens_path.stat().st_mtime > status.checked_at + 60)


async def import_history(path: Optional[Path] = None) -> ImportStatus:
    """Read the whole charging history and store it. An unconfigured car stores nothing."""
    history = await tesla_client.read_charging_history()
    if history.state is HistoryState.UNCONFIGURED:
        return ImportStatus(history.state.value, None, 0)
    await run_in(BACKGROUND, _store, history, int(time.time()), path)
    status = await run_in(BACKGROUND, load_status, path)
    logger.info("🔌 Supercharger history import: %s (%d bills stored)", status.state, status.charges)
    return status

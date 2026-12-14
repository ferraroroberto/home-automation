"""The shared SQLite connection helper."""

from __future__ import annotations

from pathlib import Path

from src._sqlite import connect


def test_a_connection_is_wal_mode_and_waits_five_seconds_on_a_lock(tmp_path: Path) -> None:
    with connect(tmp_path / "store.db") as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

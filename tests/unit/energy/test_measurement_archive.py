"""Daily full-detail files: what is saved, and that nothing is pruned unsaved.

Everything runs on ``tmp_path`` stores with an explicit ``now``.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from src import telemetry as T
from src.energy.meters import energy_history as H
from src.energy.meters import measurement_archive as A
from src.energy.solar.huawei_client import EnergyState
from src.telemetry import Reading, TelemetryConfig

_DAY = A.DAY_S
_NOW = 2_000_000_000 - 2_000_000_000 % _DAY + 12 * 3600  # noon UTC


def _day(back: int) -> int:
    """Start of the UTC day ``back`` days before today's."""
    return _NOW - 12 * 3600 - back * _DAY


def _raw(db: Path, domain: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM readings WHERE domain = ?", (domain,)).fetchone()[0]
    finally:
        conn.close()


def _store(tmp_path: Path, *days_back: int) -> Path:
    db = tmp_path / "t.sqlite3"
    T.init_db(db)
    for back in days_back:
        for i in range(12):
            T.record_readings(
                [
                    Reading("hvac", "u1", "power", value_txt="on" if i < 5 else "off"),
                    Reading("hvac", "u1", "room_temperature", value_num=18.0 + i / 4, unit="degC"),
                    Reading("circuit", "m1:1", "power_w", value_num=100.0 + i, unit="W"),
                    Reading("plug", "p1", "power_w", value_num=5.0, unit="W"),
                ],
                ts=_day(back) + 8 * 3600 + i * 300,
                path=db,
            )
    return db


def test_aged_ac_and_circuit_detail_outlives_the_raw_prune(tmp_path: Path) -> None:
    db = _store(tmp_path, 30, 3)
    T.compact_and_prune(TelemetryConfig(), now=_NOW, path=db)

    assert _raw(db, "hvac") == 24 and _raw(db, "circuit") == 12  # only the 3-day-old day stays raw
    folder = A.archive_dir(db)
    aged = A.read_day(A.day_file(folder, A.READINGS, _day(30)))
    assert len(aged) == 36 and {row["domain"] for row in aged} == {"hvac", "circuit"}
    assert A.day_file(folder, A.READINGS, _day(3)).exists()
    # The minutes the unit ran in that hour, which the rollup cannot give.
    on = [r for r in aged if r["metric"] == "power" and r["value_txt"] == "on"]
    assert len(on) * 5 == 25
    temps = [float(r["value_num"]) for r in aged if r["metric"] == "room_temperature"]
    assert temps == [18.0 + i / 4 for i in range(12)]
    assert all(r["value_num"] == "" for r in on)  # absent stays absent, never 0


def test_a_failed_write_keeps_the_raw_rows_and_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, 30, 20)
    real = A.atomic_write_bytes

    def disk_full(path: Path, data: bytes) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(A, "atomic_write_bytes", disk_full)
    T.compact_and_prune(TelemetryConfig(), now=_NOW, path=db)
    assert _raw(db, "hvac") == 48 and _raw(db, "circuit") == 24
    assert _raw(db, "plug") == 0  # a domain with no daily file is pruned as before

    monkeypatch.setattr(A, "atomic_write_bytes", real)
    T.compact_and_prune(TelemetryConfig(), now=_NOW, path=db)
    assert _raw(db, "hvac") == 0
    assert len(A.read_day(A.day_file(A.archive_dir(db), A.READINGS, _day(30)))) == 36


def test_a_file_that_does_not_read_back_is_removed_and_blocks_the_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _store(tmp_path, 30)
    real = A.atomic_write_bytes
    monkeypatch.setattr(A, "atomic_write_bytes", lambda path, data: real(path, A.lzma.compress(b"ts\n")))
    T.compact_and_prune(TelemetryConfig(), now=_NOW, path=db)
    assert not A.day_file(A.archive_dir(db), A.READINGS, _day(30)).exists()
    assert _raw(db, "hvac") == 24


def test_a_day_is_written_only_once_it_has_settled_and_never_again(tmp_path: Path) -> None:
    db = _store(tmp_path, 2, 1)
    T.compact_and_prune(TelemetryConfig(), now=_NOW, path=db)
    folder = A.archive_dir(db)
    settled = A.day_file(folder, A.READINGS, _day(2))
    assert settled.exists() and not A.day_file(folder, A.READINGS, _day(1)).exists()

    written = settled.stat().st_mtime_ns
    T.compact_and_prune(TelemetryConfig(), now=_NOW + 3600, path=db)
    assert settled.stat().st_mtime_ns == written


def test_a_raw_window_shorter_than_the_settle_time_cannot_lose_a_day(tmp_path: Path) -> None:
    db = _store(tmp_path, 1)
    T.compact_and_prune(TelemetryConfig(readings_retention_days=1), now=_NOW, path=db)
    assert _raw(db, "hvac") == 24


def test_energy_samples_are_saved_in_full_before_they_are_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "h.sqlite3"
    H.init_db(db)
    state = EnergyState(
        grid_import_w=0.0, grid_export_w=1200.0, pv_power_w=2400.0, house_consumption_w=1200.0,
        pv_surplus_w=1200.0, meter_reachable=True, inverter_reachable=True,
    )
    for i in range(60):
        H.record_sample(state, ts=_day(30) + 12 * 3600 + i * 60, path=db)

    def count() -> int:
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0]
        finally:
            conn.close()

    real = A.atomic_write_bytes

    def disk_full(path: Path, data: bytes) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(A, "atomic_write_bytes", disk_full)
    H.compact_and_prune(now=_NOW, path=db)
    assert count() == 60

    monkeypatch.setattr(A, "atomic_write_bytes", real)
    H.compact_and_prune(now=_NOW, path=db)
    assert count() == 0
    rows = A.read_day(A.day_file(A.archive_dir(db), A.ENERGY, _day(30)))
    assert len(rows) == 60 and float(rows[0]["pv_surplus_w"]) == 1200.0


def test_the_file_suffix_is_one_the_nightly_backup_copies(tmp_path: Path) -> None:
    assert A.day_file(tmp_path, A.READINGS, _day(3)).suffix == ".xz"


def test_freshness_tells_stopped_from_unknown(tmp_path: Path) -> None:
    today = date.fromtimestamp(_NOW)
    settled = date.fromordinal(today.toordinal() - 2)
    assert A.saved_state(_NOW - 300, settled, now=_NOW) == "ok"
    assert A.saved_state(_NOW - 3 * 3600, settled, now=_NOW) == "stale"
    assert A.saved_state(_NOW - 300, date.fromordinal(today.toordinal() - 5), now=_NOW) == "stale"
    assert A.saved_state(None, settled, now=_NOW) == "unknown"
    assert A.saved_state(_NOW - 300, None, now=_NOW) == "unknown"
    assert A.last_saved_day(tmp_path / "missing", A.READINGS) is None


def test_only_the_two_known_sources_are_read(tmp_path: Path) -> None:
    """A source names a table and columns, which cannot be bound as parameters."""
    db = _store(tmp_path, 3)
    other = A.ArchiveSource(name="other", table="events", columns=("ts",))
    conn = sqlite3.connect(db)
    try:
        with pytest.raises(ValueError):
            A.archive_days(conn, other, A.archive_dir(db), _NOW)
    finally:
        conn.close()
    assert not A.archive_dir(db).exists()

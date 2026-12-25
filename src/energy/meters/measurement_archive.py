"""Full-detail daily files of the measurements, kept after the raw rows are pruned.

The live databases keep raw samples for a few days: a longer window would slow
the hourly compaction, which scans them, and make every nightly backup copy a
database that keeps growing. Each finished UTC day is therefore written once to
its own compressed CSV file beside the database, and never touched again.

* **Nothing is pruned before it is saved.** :func:`archive_days` returns the
  time before which every day is safely on disk, and the stores prune no
  further than that. A failed write keeps the raw rows and is retried on the
  next compaction.
* **A file exists only once it has been read back** and matches its rows.
* **The suffix is ``.xz``, not ``.gz``,** because the nightly backup of the
  runtime-data folder skips ``*.gz`` files.

Files: ``measurements/<year>/<date>-<source>.csv.xz``, with a header row, epoch
seconds in ``ts`` and an empty cell for an absent value. There is no retention
limit: a year of every source is well under 100 MB.
"""

from __future__ import annotations

import csv
import io
import logging
import lzma
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from src._atomic_json import atomic_write_bytes
from src.safe_files.safe_export import safe_csv_writer

logger = logging.getLogger(__name__)

DAY_S = 24 * 3600

#: How long after its end a day is written. The energy sampler replays the
#: current local day after a restart, which can still add rows to the UTC day
#: that has just ended.
SETTLE_S = DAY_S

FOLDER = "measurements"


@dataclass(frozen=True)
class ArchiveSource:
    """One table, or some domains of it, saved as one file per day."""

    name: str
    table: str
    columns: Tuple[str, ...]
    #: Only rows whose ``domain`` is one of these; empty means the whole table.
    domains: Tuple[str, ...] = ()

    def where(self) -> str:
        """The row filter; domain names are code constants, bound all the same."""
        if not self.domains:
            return "1 = 1"
        return f"domain IN ({', '.join('?' * len(self.domains))})"


#: The readings that describe the house's heat and power. Other domains
#: (lights, plugs, UPS) keep only their hourly rollups.
READINGS = ArchiveSource(
    name="readings",
    table="readings",
    columns=("ts", "domain", "entity_id", "metric", "value_num", "value_txt", "unit", "quality"),
    domains=("hvac", "circuit"),
)

ENERGY = ArchiveSource(
    name="energy",
    table="samples",
    columns=(
        "ts", "grid_import_w", "grid_export_w", "pv_power_w", "house_consumption_w",
        "pv_surplus_w", "meter_reachable", "inverter_reachable",
    ),
)


def archive_dir(db_path: Path) -> Path:
    """The daily files' folder: always beside the database they come from."""
    return Path(db_path).parent / FOLDER


def day_file(folder: Path, source: ArchiveSource, day_start: int) -> Path:
    day = datetime.fromtimestamp(day_start, tz=timezone.utc).date()
    return folder / str(day.year) / f"{day.isoformat()}-{source.name}.csv.xz"


def _encode(source: ArchiveSource, rows: Sequence[sqlite3.Row]) -> bytes:
    buffer = io.StringIO()
    writer = safe_csv_writer(buffer, lineterminator="\n")
    writer.writerow(source.columns)
    writer.writerows(tuple(row) for row in rows)
    return buffer.getvalue().encode("utf-8")


def _write_day(path: Path, content: bytes) -> None:
    """Write one file and read it back; a file that does not match is removed."""
    atomic_write_bytes(path, lzma.compress(content))
    # security-exempt: the archive this app wrote itself
    if lzma.decompress(path.read_bytes()) != content:
        path.unlink()
        raise OSError(f"{path.name} did not read back as written")


def archive_days(
    conn: sqlite3.Connection, source: ArchiveSource, folder: Path, now: int
) -> int:
    """Write every settled day that has rows and no file yet.

    Returns the epoch second before which all of the source's rows are on disk:
    the caller prunes nothing newer. A day without rows gets no file and holds
    nothing back. Only :data:`READINGS` and :data:`ENERGY` are accepted: a
    source names a table and columns, which cannot be bound parameters.
    """
    if source not in (READINGS, ENERGY):
        raise ValueError(f"not an archive source: {source.name!r}")
    settled_end = (now - SETTLE_S) - ((now - SETTLE_S) % DAY_S)
    where, params = source.where(), list(source.domains)
    # security-exempt: the source is one of the two constants checked above; values are bound
    oldest = conn.execute(
        f"SELECT MIN(ts) FROM {source.table} WHERE {where}", params
    ).fetchone()[0]
    if oldest is None:
        return settled_end

    safe_before = settled_end
    for day_start in range(int(oldest) - int(oldest) % DAY_S, settled_end, DAY_S):
        path = day_file(folder, source, day_start)
        if path.exists():
            continue
        try:
            rows = conn.execute(
                f"SELECT {', '.join(source.columns)} FROM {source.table} "
                f"WHERE {where} AND ts >= ? AND ts < ? ORDER BY ts",
                [*params, day_start, day_start + DAY_S],
            ).fetchall()
            if not rows:
                continue
            _write_day(path, _encode(source, rows))
        except (OSError, lzma.LZMAError, sqlite3.Error) as exc:
            logger.error(
                "❌ Daily file %s not written, its raw rows are kept: %s", path.name, exc
            )
            safe_before = min(safe_before, day_start)
            continue
        logger.info("🗄️ Saved %d rows to %s", len(rows), path.name)
    return safe_before


def read_day(path: Path) -> List[dict]:
    """One daily file's rows as dicts of strings; an absent value is ``""``."""
    with lzma.open(path, "rt", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# ------------------------------------------------------------- freshness
_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})-([a-z]+)\.csv\.xz$")

#: A source whose newest sample is older than this has stopped being recorded:
#: three of the slowest sampler's five-minute ticks, and then some.
STALE_SAMPLE_S = 30 * 60
#: A settled day's file appears within an hour or so of the hourly compaction.
STALE_FILE_S = DAY_S + SETTLE_S + 6 * 3600


def last_saved_day(folder: Path, source: ArchiveSource) -> Optional[date]:
    """The newest day on disk for a source, ``None`` when there is none yet."""
    days = [
        date.fromisoformat(match.group(1))
        for path in folder.glob(f"*/*-{source.name}.csv.xz")
        if (match := _DAY_FILE.match(path.name))
    ]
    return max(days, default=None)


def saved_state(
    newest_sample: Optional[int], last_day: Optional[date], now: Optional[int] = None
) -> str:
    """``ok``, ``stale`` (recording or the daily files stopped) or ``unknown``.

    No daily file at all reads ``unknown``: a store younger than its first
    settled day and one whose files never worked look the same from here.
    """
    if newest_sample is None or last_day is None:
        return "unknown"
    at = int(now if now is not None else time.time())
    day_end = int(datetime(last_day.year, last_day.month, last_day.day, tzinfo=timezone.utc).timestamp()) + DAY_S
    if at - newest_sample > STALE_SAMPLE_S or at - day_end > STALE_FILE_S:
        return "stale"
    return "ok"

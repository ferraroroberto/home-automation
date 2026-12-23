"""Unified activity / event log API over :mod:`src.telemetry`.

``GET /api/activity`` reads back the unified ``events`` store — the queryable,
UI-surfaced successor to the write-only ``logs/*.jsonl`` trail and the otherwise
ephemeral RISCO event feed. Filtering is server-side: only the supplied facets
(``domain`` / ``type`` / ``since`` / ``limit``) narrow the parametrized query.
``GET /api/measurements/freshness`` says whether the AC, circuit and energy
samples are still recorded and saved to their daily files. A store that cannot
be read answers ``unknown``, never ``ok``; it is asked only when Settings opens.
Read-only; events are written by the producers (alarm/power/presence/plug/RISCO),
not here.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Response

from src import telemetry
from src.devices.elgato_display_names import load_elgato_display_names
from src.devices.hvac.display_names import load_display_names
from src.devices.tuya.tuya_display_names import load_tuya_display_names
from src.energy.meters import energy_history
from src.energy.meters import measurement_archive as archive
from src.energy.meters.circuit_prefs import load_circuit_display_names
from src.pools import HOT_POLL, ON_DEMAND, run_in
from src.presence.presence_display_names import load_presence_display_names
from src.security.security_display_names import load_security_display_names

logger = logging.getLogger(__name__)

router = APIRouter()

# Cap a single page so a malicious/typo'd query can't pull the whole store.
_MAX_LIMIT = 500

# Per-domain display-name override stores (the same the rename UIs write). Used
# to label rows with a user-chosen name instead of a raw device id.
_LABEL_LOADERS = {
    "hvac": load_display_names,
    "plug": load_tuya_display_names,
    "security": load_security_display_names,
    "light": load_elgato_display_names,
    "presence": load_presence_display_names,
    # Circuit rows are keyed "<meter_id>:<channel>" — without this
    # the readings view renders a bare MAC-and-index for the one domain
    # whose entity id is least readable.
    "circuit": load_circuit_display_names,
}


def _enrich_labels(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add a human ``label`` to each row from its domain's rename store.

    Falls back to the raw ``entity_id`` (or a fixed name for singletons like the
    UPS). Maps are loaded once per request, not per row.
    """
    maps: Dict[str, Dict[str, str]] = {}
    for domain in {r.get("domain") for r in rows}:
        loader = _LABEL_LOADERS.get(domain)
        if loader:
            try:
                maps[domain] = loader()
            except Exception:  # noqa: BLE001 — a missing/broken map just means no label
                maps[domain] = {}
    for r in rows:
        eid = r.get("entity_id")
        label = maps.get(r.get("domain"), {}).get(eid) if eid else None
        if not label and r.get("domain") == "ups":
            label = "UPS"
        r["label"] = label or eid
    return rows


@router.get("/api/activity")
async def get_activity(
    domain: Optional[str] = None,
    type: Optional[str] = None,
    since: Optional[int] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """Return recent events, newest first, filtered by the supplied facets.

    ``domain`` (e.g. ``alarm`` / ``power`` / ``plug`` / ``security``) and
    ``type`` (the event_type) are exact-match; ``since`` is an epoch-second
    lower bound; ``limit`` is clamped to ``[1, 500]``.
    """
    safe_limit = max(1, min(int(limit or 100), _MAX_LIMIT))
    try:
        events: List[Dict[str, Any]] = await run_in(HOT_POLL,
            telemetry.read_events,
            domain=domain or None,
            event_type=type or None,
            since=since,
            limit=safe_limit,
        )
    except Exception as exc:  # noqa: BLE001 — surface a clean 500, don't leak internals
        logger.warning("⚠️  Failed to read activity events: %s", exc)
        raise HTTPException(status_code=500, detail="failed to read activity log")
    return {"events": _enrich_labels(events), "count": len(events)}


@router.get("/api/activity/domains")
async def get_activity_domains() -> Dict[str, Any]:
    """Distinct domains present in the store — populates the UI filter dropdown."""
    try:
        rows = await run_in(HOT_POLL, telemetry.read_events, limit=_MAX_LIMIT)
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️  Failed to read activity domains: %s", exc)
        raise HTTPException(status_code=500, detail="failed to read activity log")
    domains = sorted({r["domain"] for r in rows if r.get("domain")})
    return {"domains": domains}


@router.get("/api/activity/readings")
async def get_readings(
    domain: Optional[str] = None,
    entity: Optional[str] = None,
    metric: Optional[str] = None,
    since: Optional[int] = None,
    limit: int = 200,
) -> Dict[str, Any]:
    """Return recent device readings, newest first, filtered by the supplied facets.

    Powers the Activity log's readings view. ``value_num`` passes through
    unchanged — ``None`` (asleep) stays ``None``, never 0.
    """
    safe_limit = max(1, min(int(limit or 200), _MAX_LIMIT))
    try:
        readings: List[Dict[str, Any]] = await run_in(HOT_POLL,
            telemetry.read_readings,
            domain=domain or None,
            entity_id=entity or None,
            metric=metric or None,
            since=since,
            limit=safe_limit,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️  Failed to read telemetry readings: %s", exc)
        raise HTTPException(status_code=500, detail="failed to read telemetry readings")
    return {"readings": _enrich_labels(readings), "count": len(readings)}


# ------------------------------------------------- are the measurements saved
def _freshness_source(
    source_id: str,
    newest: Callable[[], Optional[int]],
    source: archive.ArchiveSource,
    db_path: Any,
) -> Dict[str, Any]:
    newest_ts = last_day = None
    try:
        newest_ts = newest()
        last_day = archive.last_saved_day(archive.archive_dir(db_path), source)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("⚠️ Measurement freshness unknown for %s: %s", source_id, exc)
    return {
        "id": source_id,
        "newest_ts": newest_ts,
        "last_saved_day": last_day.isoformat() if last_day else None,
        "state": archive.saved_state(newest_ts, last_day),
    }


def _read_freshness() -> List[Dict[str, Any]]:
    return [
        _freshness_source(
            "hvac", lambda: telemetry.newest_reading_ts("hvac"),
            archive.READINGS, telemetry.DEFAULT_DB_PATH,
        ),
        _freshness_source(
            "circuit", lambda: telemetry.newest_reading_ts("circuit"),
            archive.READINGS, telemetry.DEFAULT_DB_PATH,
        ),
        _freshness_source(
            "energy", energy_history.newest_sample_ts,
            archive.ENERGY, energy_history.DEFAULT_DB_PATH,
        ),
    ]


@router.get("/api/measurements/freshness")
async def get_freshness(response: Response) -> Dict[str, Any]:
    """Each source's newest sample and last saved day; the worst state leads."""
    response.headers["Cache-Control"] = "no-store"
    sources = await run_in(ON_DEMAND, _read_freshness)
    states = {item["state"] for item in sources}
    state = next((s for s in ("stale", "unknown") if s in states), "ok")
    return {"state": state, "sources": sources}

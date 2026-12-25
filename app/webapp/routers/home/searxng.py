"""SearXNG status + start control.

``GET /api/searxng`` returns one flattened :class:`~src.voice.searxng_client.SearxngState`
(container status, ``/healthz`` reachability, url). Any read problem (container
not found, stopped, or up-but-unreachable) rides in the body so the Home card
can render a useful message — the network/UPS "partial data stays 200" idiom.

``POST /api/searxng/start`` runs ``docker compose up -d`` (idempotent) and
reads the state back (the ``units.py`` write-then-read idiom). A missing
``SEARXNG_COMPOSE_PATH`` is a 503; any other start failure is a 502.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException

from src.pools import HOT_POLL, ON_DEMAND, run_in
from src.safe_files.safe_redact import redact
from src.voice.searxng_client import (
    SearxngCommandError,
    SearxngConfigError,
    fetch_searxng_state,
    start_searxng,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/searxng")
async def get_searxng() -> Dict[str, Any]:
    """Return the SearXNG container's live status."""
    try:
        state = await run_in(HOT_POLL, fetch_searxng_state)
    except SearxngCommandError as exc:
        logger.warning("⚠️  SearXNG status read failed: %s", exc)
        raise HTTPException(status_code=502, detail=redact(exc))
    return {"searxng": state.to_dict()}


@router.post("/api/searxng/start")
async def control_searxng_start() -> Dict[str, Any]:
    """Bring the SearXNG container up (idempotent) and return the read-back state."""
    try:
        state = await run_in(ON_DEMAND, start_searxng)
    except SearxngConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))
    except SearxngCommandError as exc:
        logger.warning("⚠️  SearXNG start failed: %s", exc)
        raise HTTPException(status_code=502, detail=redact(exc))
    return {"searxng": state.to_dict()}

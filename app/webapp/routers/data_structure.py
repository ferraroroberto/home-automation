"""Settings > Data structure: ``GET /api/schema`` for the vendored viewer.

The vendored route factory runs in the default thread pool, so this router calls
its payload function on a named pool instead. The reply holds no row of data and
no path. Auth is the app-level ``BearerTokenMiddleware``.
"""

from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Response

from src.data_structure import databases
from src.data_structure.schema_routes import database_payload
from src.pools import ON_DEMAND, run_in

router = APIRouter()


def _read() -> List[Dict[str, Any]]:
    return [database_payload(database) for database in databases()]


@router.get("/api/schema")
async def get_schema(response: Response) -> Dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"databases": await run_in(ON_DEMAND, _read)}

"""``GET /api/remote-access``: whether other devices can open the app, for Settings."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter

from app.webapp.bind import started_state
from src import remote_bind

router = APIRouter()


@router.get("/api/remote-access")
def remote_access() -> dict[str, Optional[object]]:
    """The state the launcher started the app in and the one line that says what it means.

    ``state`` is null when the app was not started through the launcher
    (a bare ``uvicorn``, a test): nothing is known, so nothing is claimed.
    """
    state = started_state()
    return {
        "state": state,
        "remote": state in remote_bind.REMOTE_STATES,
        "hint": remote_bind.hint(state) if state else "",
    }

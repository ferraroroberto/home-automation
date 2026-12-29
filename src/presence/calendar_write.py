"""This app's Google Calendar grant: which token it holds and how it writes.

Auth, the Calendar client and the fleet marker are the vendored
:mod:`src.google_oauth`; only the choices that are this app's own live here.
The one OAuth client is shared by the fleet and read by the consent alone, from
outside every repo (project-scaffolding ``docs/google-oauth.md``). The token is
this app's own, with ``calendar.events`` as its only scope.

:mod:`src.presence.calendar_events` stays pure parsing and shaping.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv

from src.devices.actuation_guard import refuse_if_blocked
from src.google_oauth import (
    CALENDAR_EVENTS,
    CalendarClient,
    build_calendar_client,
    safe_error_detail,
)
from src.runtime_data import runtime_data_dir
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

APP_NAME = "home-automation"  # term-app-exempt: this app's fixed identifier
SCOPES = (CALENDAR_EVENTS,)

# The token the consent command writes, gitignored under config/.
TOKEN_PATH = CONFIG_DIR / "google_calendar_token.json"
# A token minted before the shared client. Voice events keep working on it
# until the consent writes TOKEN_PATH; Settings reports TOKEN_PATH only.
LEGACY_TOKEN_PATH = CONFIG_DIR / "calendar_write_token.json"

# Shown in Settings and the docs: relative, so it names no user or machine path.
CONSENT_COMMAND = (
    r".venv\Scripts\python.exe -m src.google_oauth "
    r"--token config\google_calendar_token.json --scope calendar.events"
)


class CalendarWriteError(Exception):
    """Raised when the calendar client can't be built or a write fails.

    The router catches this and speaks a fallback instead of a bare 500 —
    the same "always say something" contract as every other voice endpoint.
    """


def timezone_name() -> str:
    """IANA timezone stamped on created events (household default)."""

    load_dotenv()
    return os.getenv("GOOGLE_CALENDAR_TIMEZONE") or "Europe/Madrid"


def write_token_path() -> Path:
    """The token a write uses: this app's shared-client one once it exists."""

    if not TOKEN_PATH.exists() and LEGACY_TOKEN_PATH.exists():
        # security-exempt: logs the fixed consent command, no token or secret value
        logger.info("ℹ️ writing with the old calendar token; run the consent: %s", CONSENT_COMMAND)
        return LEGACY_TOKEN_PATH
    return TOKEN_PATH


def _build_client() -> CalendarClient:
    # A delete backs the event up here first; this app only inserts.
    return build_calendar_client(
        write_token_path(),
        app=APP_NAME,
        scopes=SCOPES,
        backup_root=runtime_data_dir(APP_NAME) / "calendar-backups",
    )


def insert_event(
    event_body: Dict[str, Any],
    calendar_id: str = "primary",
    client: Optional[CalendarClient] = None,
) -> Dict[str, Any]:
    """Create ``event_body``, carrying the fleet marker, on ``calendar_id``.

    Returns the created event resource. Without a ``client`` this writes to the
    real calendar, which a test or disposable instance refuses.
    """

    owned = client is None
    if owned:
        refuse_if_blocked("Google Calendar event insert")
    try:
        client = client or _build_client()
        try:
            return client.insert_event(calendar_id=calendar_id, event=event_body)
        finally:
            if owned:
                client.close()
    except Exception as exc:  # noqa: BLE001 — every failure is spoken, never a bare 500
        # safe_error_detail never repeats Google's text, which can quote the event.
        raise CalendarWriteError(safe_error_detail(exc, "Calendar")) from None

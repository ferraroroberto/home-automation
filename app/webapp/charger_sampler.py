"""Background charger sampler — owned by the webapp lifecycle, read-only.

One asyncio task started in the FastAPI lifespan, only where the automation
engines are on. Once a minute it reads the home charger (local and free) through
the ``charger`` snapshot, so the page and the sampler share one read, and
records the charging session in progress. Without ``V2C_CHARGER_MAC`` a tick
does nothing and opens no store. A read that failed records nothing.
"""

from __future__ import annotations

import asyncio
import logging

from app.webapp import read_snapshot
from app.webapp._task_loop import run_loop
from src.devices.car import tesla_history
from src.devices.car.charger_client import fetch_status
from src.devices.car.charger_sessions import SessionTracker, record_reading
from src.pools import BACKGROUND, run_in

logger = logging.getLogger(__name__)

_INTERVAL_S = 60


async def _tick(tracker: SessionTracker) -> None:
    status = await read_snapshot.read_fresh("charger", fetch_status)
    if status.reading is None:
        return
    await run_in(BACKGROUND, tesla_history.init_db)
    await run_in(BACKGROUND, record_reading, tracker, status.reading)


def start_charger_sampler() -> asyncio.Task:
    """Start the sampler task. It reads only once a charger is set up."""
    tracker = SessionTracker()
    return asyncio.create_task(
        run_loop(
            lambda: _tick(tracker),
            _INTERVAL_S,
            logger=logger,
            name="Charger sampler",
            start_msg="🔌 Charger sampler started (every %ds)" % _INTERVAL_S,
            tick_fail_msg="⚠️ Charger sample failed: %s",
        ),
        name="charger-sampler",
    )

"""Background read of the Home Assistant GPS watches into its own cache.

``GET /api/presence`` and the locator read this cache, so neither waits on Home
Assistant. It shares nothing with the Find My refresher: a failure of one never
blanks the other.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from app.webapp._task_loop import run_loop
from src._env import _env_float
from src.location_config import load_location_config
from src.presence.ha_watch import (
    STATUS_OK,
    HaReading,
    load_ha_trackers,
    read_ha_trackers,
    unconfigured_readings,
)
from src.presence.presence_client import DEFAULT_HOME_RADIUS_M
from src.voice.ha_client import HaClientError, HomeAssistantClient

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_S = 60


@dataclass
class HaWatchCache:
    """Latest reading of every configured watch."""

    readings: list[HaReading] = field(default_factory=list)
    refreshed_at: Optional[datetime] = None


_CACHE = HaWatchCache()


def get_ha_cache() -> HaWatchCache:
    """Return the current watch cache."""

    return _CACHE


async def refresh_ha_once() -> HaWatchCache:
    """Read the configured watches once; with none configured, ask nothing."""

    global _CACHE
    trackers = load_ha_trackers()
    if not trackers:
        _CACHE = HaWatchCache()
        return _CACHE
    previous = {reading.entity.entity_id: reading for reading in _CACHE.readings}
    async with aiohttp.ClientSession() as session:
        try:
            client = HomeAssistantClient(session)
        except HaClientError:
            readings = unconfigured_readings(trackers, previous)
        else:
            readings = await read_ha_trackers(
                client,
                trackers,
                previous,
                location=load_location_config(),
                home_radius_m=_env_float("PRESENCE_HOME_RADIUS_M", DEFAULT_HOME_RADIUS_M),
            )
    _log_status_changes(previous, readings)
    _CACHE = HaWatchCache(readings=readings, refreshed_at=datetime.now(timezone.utc))
    return _CACHE


def _log_status_changes(previous: dict[str, HaReading], readings: list[HaReading]) -> None:
    for index, reading in enumerate(readings, start=1):
        before = previous.get(reading.entity.entity_id)
        if before is not None and before.status == reading.status:
            continue
        log = logger.info if reading.status == STATUS_OK else logger.warning
        log("📍 Home Assistant watch %d: %s", index, reading.status)


def start_presence_ha_refresher() -> Optional[asyncio.Task]:
    """Start the watch refresher; it idles while no watch is configured."""

    return asyncio.create_task(
        run_loop(
            refresh_ha_once,
            REFRESH_INTERVAL_S,
            logger=logger,
            name="Presence watch refresher",
            start_msg="📍 Presence watch refresher started (interval %ds)" % REFRESH_INTERVAL_S,
            tick_fail_msg="⚠️ Presence watch refresh failed: %s",
        ),
        name="presence-ha-refresher",
    )

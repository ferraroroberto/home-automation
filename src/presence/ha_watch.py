"""GPS watch positions read from Home Assistant, display-only.

A watch worn by a household member reaches this app through Home Assistant: one
``device_tracker`` entity for the position and, optionally, one battery sensor.
The position comes from an unofficial vendor cloud and is minutes old at best,
so it feeds the People list and the locator only. Nothing here writes the
presence state automation reads, and no automation module imports this one.

``config/presence_ha_trackers.json`` (gitignored, ``.sample.json`` committed)
names the entities. Absent or empty means the feature is off.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src._numbers import optional_float
from src.location_config import LocationConfig
from src.presence.presence_client import PresenceEntity, distance_m
from src.runtime_files import CONFIG_DIR
from src.voice.ha_client import HaClientError, HomeAssistantClient

logger = logging.getLogger("presence")

TRACKERS_PATH = CONFIG_DIR / "presence_ha_trackers.json"

STATUS_OK = "ok"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_UNREACHABLE = "unreachable"
STATUS_MISSING = "missing"
STATUS_UNAVAILABLE = "unavailable"
STATUS_NO_COORDINATES = "no_coordinates"

_NO_VALUE_STATES = ("unavailable", "unknown")


@dataclass(frozen=True)
class HaTracker:
    """One configured watch: its position entity and optional battery entity."""

    tracker_entity_id: str
    battery_entity_id: Optional[str] = None


@dataclass(frozen=True)
class HaReading:
    """The last known fix of one watch and how the latest read of it went."""

    entity: PresenceEntity
    status: str


def load_ha_trackers(path: Optional[Path] = None) -> List[HaTracker]:
    """Return the configured trackers, ``[]`` when absent or unreadable."""

    target = Path(path) if path is not None else TRACKERS_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning("⚠️ %s unreadable, no watch is read: %s", target.name, exc)
        return []
    if not isinstance(raw, list):
        logger.warning("⚠️ %s is not a list, no watch is read", target.name)
        return []
    trackers: Dict[str, HaTracker] = {}
    for row in raw:
        if not isinstance(row, dict):
            continue
        tracker_id = str(row.get("tracker_entity_id") or "").strip()
        if not tracker_id:
            continue
        battery_id = str(row.get("battery_entity_id") or "").strip()
        trackers[tracker_id] = HaTracker(tracker_id, battery_id or None)
    return list(trackers.values())


def _blank_entity(entity_id: str, name: str) -> PresenceEntity:
    """A watch with no fix: neither home nor away."""

    return PresenceEntity(
        entity_id=entity_id,
        name=name,
        model=None,
        device_class="Watch",
        latitude=None,
        longitude=None,
        horizontal_accuracy_m=None,
        last_seen=None,
        battery_level_pct=None,
        battery_status=None,
    )


def _fix_time(value: Any) -> Optional[datetime]:
    """Parse ``position_timestamp``; a value with no offset is UTC."""

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def _battery_pct(client: HomeAssistantClient, entity_id: Optional[str]) -> Optional[int]:
    if entity_id is None:
        return None
    try:
        payload = await client.state(entity_id)
    except HaClientError as exc:
        logger.debug("watch battery not read: %s", exc)
        return None
    value = optional_float(payload.get("state"))
    return None if value is None else round(value)


def _failed(tracker: HaTracker, status: str, previous: Optional[HaReading]) -> HaReading:
    """A read that yielded no fix keeps the last one, whatever it said."""

    entity = (
        previous.entity
        if previous is not None
        else _blank_entity(tracker.tracker_entity_id, tracker.tracker_entity_id)
    )
    return HaReading(entity, status)


async def _read_one(
    client: HomeAssistantClient,
    tracker: HaTracker,
    previous: Optional[HaReading],
    *,
    location: Optional[LocationConfig],
    home_radius_m: float,
) -> HaReading:
    try:
        payload = await client.state(tracker.tracker_entity_id)
    except HaClientError as exc:
        status = STATUS_MISSING if exc.status == 404 else STATUS_UNREACHABLE
        return _failed(tracker, status, previous)
    if str(payload.get("state")) in _NO_VALUE_STATES:
        return _failed(tracker, STATUS_UNAVAILABLE, previous)
    attrs = payload.get("attributes") or {}
    latitude = optional_float(attrs.get("latitude"))
    longitude = optional_float(attrs.get("longitude"))
    if latitude is None or longitude is None:
        return _failed(tracker, STATUS_NO_COORDINATES, previous)

    distance = None
    if location is not None:
        distance = distance_m(location.lat, location.lon, latitude, longitude)
    entity = PresenceEntity(
        entity_id=tracker.tracker_entity_id,
        name=str(attrs.get("friendly_name") or tracker.tracker_entity_id),
        model=None,
        device_class="Watch",
        latitude=latitude,
        longitude=longitude,
        horizontal_accuracy_m=optional_float(attrs.get("gps_accuracy")),
        last_seen=_fix_time(attrs.get("position_timestamp")),
        battery_level_pct=await _battery_pct(client, tracker.battery_entity_id),
        battery_status=None,
        distance_from_home_m=distance,
        at_home=None if distance is None else distance <= home_radius_m,
    )
    return HaReading(entity, STATUS_OK)


async def read_ha_trackers(
    client: HomeAssistantClient,
    trackers: List[HaTracker],
    previous: Dict[str, HaReading],
    *,
    location: Optional[LocationConfig],
    home_radius_m: float,
) -> List[HaReading]:
    """Read every configured watch; a failure never turns one Away."""

    return [
        await _read_one(
            client,
            tracker,
            previous.get(tracker.tracker_entity_id),
            location=location,
            home_radius_m=home_radius_m,
        )
        for tracker in trackers
    ]


def unconfigured_readings(
    trackers: List[HaTracker], previous: Dict[str, HaReading]
) -> List[HaReading]:
    """Every watch when Home Assistant itself has no URL or token."""

    return [
        _failed(tracker, STATUS_NOT_CONFIGURED, previous.get(tracker.tracker_entity_id))
        for tracker in trackers
    ]

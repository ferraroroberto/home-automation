"""Unit read + control API over the MELCloud Home core.

``GET /api/units`` returns every air-to-air unit's live state; ``POST
/api/units/{id}`` writes the changed controls and returns the read-back
snapshot so the client can re-render just that card.

The device list is served from :data:`UNITS_SNAPSHOT`: a MELCloud
fetch is a full login (~1.6 s), so it runs off the request path. Only the raw
device list is cached; display names, rules, schedules and boost state are
still layered on per request.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any, Dict, List, Optional

from aiomelcloudhome import (
    ATAFanSpeed,
    ATAOperationMode,
    ATAVaneHorizontal,
    ATAVaneVertical,
)
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ValidationError, field_validator

from app.webapp import automation
from app.webapp.read_snapshot import ReadSnapshot
from app.webapp.routers._helpers import _entry_payload, make_display_name_endpoint
from src._schedule_store import StoreUnreadableError, next_fire
from src.devices.hvac.display_names import load_display_names, set_display_name
from src.devices.hvac.hvac_automation import (
    MIN_SETTLE_INTERVAL_S,
    BoostCoordinatorConfig,
    ScheduleEntry,
    TempRule,
    boosted_target,
    clean_schedule_entry,
    load_boost_config,
    load_rules,
    load_schedules,
    save_boost_config,
    schedule_time,
    set_rule,
    set_schedules,
    target_for_mode,
)
from src.devices.hvac.hvac_presets import recorded_edit
from src.devices.hvac.melcloud_client import (
    DeviceInfo,
    DeviceNotFoundError,
    MelCloudConfigError,
    fetch_devices,
    set_device_state,
)
from src.local_time import HOME_TZ
from src.safe_files.safe_body import limited_json
from src.safe_files.safe_redact import redact

#: A week of schedule entries is a few kilobytes.
MAX_SCHEDULE_BYTES = 256 * 1024

logger = logging.getLogger(__name__)

router = APIRouter()

# Ticked while read within its demand window: the PWA polls every 30 s and
# Home Assistant every 30 s, so a tick per 30 s is no more MELCloud traffic
# than those polls each logging in, as they did before.
UNITS_SNAPSHOT: ReadSnapshot[List[DeviceInfo]] = ReadSnapshot(
    "units",
    lambda: fetch_devices(),  # looked up per call, so tests can patch it
    max_age_s=60.0,
    tick_s=30.0,
)


def _next_schedule_time(
    entries: List[ScheduleEntry], now: Optional[datetime] = None
) -> Optional[str]:
    """``HH:MM`` of the soonest upcoming run."""
    at = now or datetime.now(HOME_TZ)
    runs = [run for run in (next_fire(entry, at) for entry in entries) if run]
    return min(runs).strftime("%H:%M") if runs else None


def _schedule_summary(entries: Optional[List[ScheduleEntry]]) -> Dict[str, Any]:
    items = entries or []
    enabled_count = sum(1 for e in items if e.enabled)
    next_time = _next_schedule_time(items)
    return {
        "enabled": enabled_count > 0,
        "count": enabled_count,
        "next_time": next_time,
        # Compatibility with the issue-83 tile shape / old PWA shells.
        "time": next_time,
    }


def _unit_dict(
    d: DeviceInfo,
    display_names: Optional[Dict[str, str]] = None,
    rules: Optional[Dict[str, TempRule]] = None,
    schedules: Optional[Dict[str, List[ScheduleEntry]]] = None,
) -> Dict[str, Any]:
    """Flatten a :class:`DeviceInfo` into a JSON-serialisable dict."""
    overrides = display_names or {}
    rule = (rules or {}).get(d.unit_id)
    schedule_entries = (schedules or {}).get(d.unit_id, [])
    rule_target = target_for_mode(rule, d.operation_mode) if rule is not None else None
    boost_active = automation.get_boost_active(d.unit_id)
    # Signed delta the running engine is actually applying — reuses
    # boosted_target() so the UI never re-derives the cool/heat sign itself.
    boost_delta_c: Optional[float] = None
    if boost_active and rule is not None and rule_target is not None:
        effective_target = boosted_target(
            operation_mode=d.operation_mode,
            target=rule_target,
            boost_offset_c=rule.boost_offset_c,
            is_boosting=True,
        )
        if effective_target is not None:
            boost_delta_c = effective_target - rule_target
    return {
        "unit_id": d.unit_id,
        "name": d.name,
        "display_name": overrides.get(d.unit_id) or None,
        "building": d.building,
        "power": d.power,
        "operation_mode": d.operation_mode,
        "room_temperature": d.room_temperature,
        "set_temperature": d.set_temperature,
        "fan_speed": d.fan_speed,
        # False when the unit's WiFi adapter has lost its cloud connection —
        # the PWA dims the card and inerts its controls.
        "reachable": d.reachable,
        "operation_modes": d.operation_modes,
        "fan_speeds": d.fan_speeds,
        "temp_step": d.temp_step,
        # temp_ranges maps mode -> [min, max] (tuple → list for JSON).
        "temp_ranges": {k: list(v) for k, v in d.temp_ranges.items()},
        "vane_vertical": d.vane_vertical,
        "vane_horizontal": d.vane_horizontal,
        "vane_vertical_options": d.vane_vertical_options,
        "vane_horizontal_options": d.vane_horizontal_options,
        "has_vane_vertical": d.has_vane_vertical,
        "has_vane_horizontal": d.has_vane_horizontal,
        "temperature_rule": {
            "enabled": bool(rule and rule.enabled),
            "active_target": rule_target,
            "boost_enabled": bool(rule and rule.boost_enabled),
            "boost_offset_c": rule.boost_offset_c if rule else None,
            # Live — whether the running automation engine currently has this
            # unit solar-boosted, not a persisted field.
            "boost_active": boost_active,
            # Signed delta actually applied while boosting — negative
            # when cooling, positive when heating; None when not boosting.
            "boost_delta_c": boost_delta_c,
        },
        "schedule": _schedule_summary(schedule_entries),
        # Live — the engine reads this unit as on but not running; the PWA
        # shows it idle instead of heating/cooling.
        "idle": automation.get_idle_flagged(d.unit_id),
        # Live: a change made by hand that the engine leaves alone until
        # ``until`` (null when no schedule entry is ahead) or a resume.
        "override": automation.get_override(d.unit_id, schedule_entries),
    }


def _decoration(load, label: str, empty):
    """Read a store that only *decorates* a unit payload, never decides on it.

    These reads are display enrichment layered onto the live MELCloud device
    list, and they are never written back — so a momentarily unreadable file
    degrades to "no rules/schedules shown this poll" with a logged
    warning, instead of 500-ing `GET /api/units` and taking the PWA home grid
    and the Home Assistant `climate` platform down over a file that has nothing
    to do with the device list. Decision paths deliberately do the opposite and
    refuse to act.
    """

    try:
        return load()
    except StoreUnreadableError as exc:
        logger.warning("⚠️ %s unreadable this poll; showing none (%s)", label, exc)
        return empty


@router.get("/api/units")
async def list_units() -> Dict[str, Any]:
    try:
        devices, snapshot = await UNITS_SNAPSHOT.read()
    except MelCloudConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))
    except Exception as exc:  # noqa: BLE001 — surface any API/network error
        logger.warning("⚠️  Failed to fetch units: %s", exc)
        raise HTTPException(status_code=502, detail=f"failed to fetch units: {redact(exc)}")
    display_names = load_display_names()
    rules = _decoration(load_rules, "config/hvac_rules.json", {})
    schedules = _decoration(load_schedules, "config/hvac_schedules.json", {})
    return {
        "units": [_unit_dict(d, display_names, rules, schedules) for d in devices],
        "snapshot": snapshot,
    }


# ── valid enum values for the control body validator ──────────────────────────
_VALID_OPERATION_MODES: frozenset[str] = frozenset(m.value for m in ATAOperationMode)
_VALID_FAN_SPEEDS: frozenset[str] = frozenset(f.value for f in ATAFanSpeed)
_VALID_VANE_VERTICAL: frozenset[str] = frozenset(v.value for v in ATAVaneVertical)
_VALID_VANE_HORIZONTAL: frozenset[str] = frozenset(v.value for v in ATAVaneHorizontal)


class ControlPayload(BaseModel):
    """Validated body for ``POST /api/units/{unit_id}``.

    All fields are optional so the client can send only what changed.
    Unknown or non-coercible values return 422 (Unprocessable Entity) rather
    than reaching the hardware as a 502.  ``set_temperature`` is accepted as
    any float here; per-mode clamping to the unit's ``temp_ranges`` is applied
    inside ``set_device_state`` before the write reaches ``control_ata_unit``.
    """

    power: Optional[bool] = None
    operation_mode: Optional[str] = None
    set_temperature: Optional[float] = None
    fan_speed: Optional[str] = None
    vane_vertical_direction: Optional[str] = None
    vane_horizontal_direction: Optional[str] = None

    @field_validator("operation_mode")
    @classmethod
    def _check_operation_mode(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_OPERATION_MODES:
            raise ValueError(
                f"operation_mode must be one of {sorted(_VALID_OPERATION_MODES)}"
            )
        return v

    @field_validator("fan_speed")
    @classmethod
    def _check_fan_speed(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_FAN_SPEEDS:
            raise ValueError(f"fan_speed must be one of {sorted(_VALID_FAN_SPEEDS)}")
        return v

    @field_validator("vane_vertical_direction")
    @classmethod
    def _check_vane_vertical(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_VANE_VERTICAL:
            raise ValueError(
                f"vane_vertical_direction must be one of {sorted(_VALID_VANE_VERTICAL)}"
            )
        return v

    @field_validator("vane_horizontal_direction")
    @classmethod
    def _check_vane_horizontal(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_VANE_HORIZONTAL:
            raise ValueError(
                f"vane_horizontal_direction must be one of {sorted(_VALID_VANE_HORIZONTAL)}"
            )
        return v


make_display_name_endpoint(
    router, "/api/units/{item_id}/display_name", "unit_id", set_display_name
)


@router.post("/api/units/{unit_id}")
async def control_unit(unit_id: str, payload: ControlPayload) -> Dict[str, Any]:
    # Only forward the fields the client actually sent (non-None values).
    # FastAPI / Pydantic already rejected malformed types with 422 before we get here.
    kwargs = payload.model_dump(exclude_none=True)
    try:
        async with automation.manual_change(unit_id, **kwargs):
            updated = await set_device_state(unit_id, **kwargs)
    except MelCloudConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))
    except DeviceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 — surface any API/network error
        # The write may have half-applied: don't serve the pre-write state.
        UNITS_SNAPSHOT.invalidate()
        logger.warning("⚠️  Failed to control unit %s: %s", unit_id, exc)
        raise HTTPException(status_code=502, detail=f"failed to apply: {redact(exc)}")
    UNITS_SNAPSHOT.update(
        lambda devices: [updated if d.unit_id == unit_id else d for d in devices]
    )
    display_names = load_display_names()
    rules = _decoration(load_rules, "config/hvac_rules.json", {})
    schedules = _decoration(load_schedules, "config/hvac_schedules.json", {})
    return _unit_dict(updated, display_names, rules, schedules)


@router.post("/api/units/{unit_id}/resume")
async def resume_unit(unit_id: str) -> Dict[str, Any]:
    """End the unit's manual override and write what its schedule wants now.

    ``unit`` is the read-back when something was written. Asking again is
    harmless: ``resumed`` is false when nothing was overridden.
    """
    try:
        resumed, updated = await automation.resume_unit(unit_id)
    except MelCloudConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))
    except DeviceNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 — surface any API/network error
        logger.warning("⚠️  Failed to resume unit %s: %s", unit_id, exc)
        raise HTTPException(status_code=502, detail=f"failed to resume: {redact(exc)}")
    body: Dict[str, Any] = {"resumed": resumed, "override": None}
    if updated is not None:
        UNITS_SNAPSHOT.update(
            lambda devices: [updated if d.unit_id == unit_id else d for d in devices]
        )
        body["unit"] = _unit_dict(
            updated,
            load_display_names(),
            _decoration(load_rules, "config/hvac_rules.json", {}),
            _decoration(load_schedules, "config/hvac_schedules.json", {}),
        )
    return body


class RulePayload(BaseModel):
    """Dynamic-setpoint rule for one unit (per-mode desired room temps)."""

    enabled: bool = False
    cool_target: Optional[float] = None
    heat_target: Optional[float] = None
    boost_enabled: bool = False
    boost_offset_c: float = 2.0
    weekend_cool_target: Optional[float] = None
    weekend_heat_target: Optional[float] = None
    early_start_enabled: bool = False


class ScheduleEntryPayload(BaseModel):
    """The fields of an entry whose type is checked; the shared core cleans the rest."""

    id: Optional[str] = None
    enabled: bool = True
    time: str = "08:00"
    power: bool = True
    operation_mode: Optional[str] = None
    set_temperature: Optional[float] = None
    target_temperature: Optional[float] = None
    fan_speed: Optional[str] = None
    vane_vertical_direction: Optional[str] = None
    vane_horizontal_direction: Optional[str] = None


def _new_schedule_id() -> str:
    return "sched-" + uuid.uuid4().hex[:10]


def _coerce_schedule_entries(body: Any) -> List[ScheduleEntry]:
    """Accept the new {entries:[...]} shape and the old single-object shape."""
    if isinstance(body, dict) and isinstance(body.get("entries"), list):
        raw_entries = body["entries"]
    elif isinstance(body, list):
        raw_entries = body
    elif isinstance(body, dict):
        raw_entries = [body]
    else:
        raise HTTPException(status_code=400, detail="expected a JSON object or list")

    entries: List[ScheduleEntry] = []
    seen: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="schedule entries must be objects")
        try:
            payload = ScheduleEntryPayload(**raw)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        at = schedule_time(payload.time or "08:00")
        if at is None:
            raise HTTPException(status_code=400, detail=f"invalid time '{payload.time}'")
        checked = {**raw, **payload.model_dump(), "time": at}
        entry = clean_schedule_entry(checked, _new_schedule_id())
        while entry.id in seen:
            entry = replace(entry, id=_new_schedule_id())
        seen.add(entry.id)
        entries.append(entry)
    return entries


@router.get("/api/units/{unit_id}/rule")
async def get_rule(unit_id: str) -> Dict[str, Any]:
    return asdict(load_rules().get(unit_id) or TempRule())


@router.put("/api/units/{unit_id}/rule")
async def update_rule(unit_id: str, payload: RulePayload) -> Dict[str, Any]:
    try:
        stored = load_rules().get(unit_id) or TempRule()
        # A page still open from an older build does not send every field: an
        # omitted one keeps its stored value instead of being cleared.
        kept = {
            name: getattr(stored, name)
            for name in ("weekend_cool_target", "weekend_heat_target", "early_start_enabled")
            if name not in payload.model_fields_set
        }
        rule = TempRule(**{**payload.model_dump(), **kept})
        with recorded_edit("rule", unit_id):
            set_rule(unit_id, rule)
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️  Failed to save rule for %s: %s", unit_id, exc)
        raise HTTPException(status_code=500, detail=f"failed to save rule: {redact(exc)}")
    return asdict(rule)


# ------------------------------------------------- solar-boost coordinator
# The fleet-level knobs sequencing solar boost across units. Fleet
# -wide rather than per-unit, so the path is ``/api/hvac/...`` and not under
# ``/api/units/{id}`` — but it stays in this router because this is where HVAC
# rule/schedule config already lives. Its editor is a card on the **Energy tab**
# (next to the PV-system card): boost is a solar-load-balancing
# concern, and that is the tab a user tunes solar behaviour on.
#
# Deliberately a JSON store re-read per tick, not `.env`: the `HVAC_BOOST_*`
# hysteresis knobs are frozen into `AutomationConfig` at start-up and cannot
# change without a tray restart. These can.


class BoostCoordinatorPayload(BaseModel):
    """Coordinator knobs as the editor sends them.

    Every field is optional so a card that saves one row on blur doesn't have to
    restate the others; an omitted field keeps its stored value.
    """

    settle_interval_s: Optional[int] = None
    admission_margin_w: Optional[float] = None
    hard_deficit_w: Optional[float] = None


def _boost_coordinator_payload(config: BoostCoordinatorConfig) -> Dict[str, Any]:
    """Flatten the config plus the bounds the editor renders its inputs from."""
    return {
        "settle_interval_s": config.settle_interval_s,
        "admission_margin_w": config.admission_margin_w,
        "hard_deficit_w": config.hard_deficit_w,
        # Served rather than duplicated in the frontend: the floor exists for a
        # physical reason (the solar meter's publish cadence), so the input's
        # `min` must track the backend's, not a hand-copied constant.
        "min_settle_interval_s": MIN_SETTLE_INTERVAL_S,
    }


@router.get("/api/hvac/boost-coordinator")
async def get_boost_coordinator() -> Dict[str, Any]:
    """The fleet solar-boost sequencing knobs.

    Always 200: an absent or malformed file means "defaults", never a 500 — the
    engine has to keep running off a hand-broken config. That promise now has to
    be kept explicitly, since the underlying store raises on an
    unreadable read rather than quietly returning empty.
    """
    return _boost_coordinator_payload(
        _decoration(load_boost_config, "config/hvac_boost.json", BoostCoordinatorConfig())
    )


@router.put("/api/hvac/boost-coordinator")
async def update_boost_coordinator(payload: BoostCoordinatorPayload) -> Dict[str, Any]:
    """Replace the coordinator knobs, writing ``config/hvac_boost.json`` atomically.

    Strict, unlike the read path: an out-of-range value is a 400 naming the field
    (notably a settle interval under the 5-minute floor), never a silent clamp.
    The engine re-reads the file on its next tick — no restart.
    """
    stored = load_boost_config()
    config = BoostCoordinatorConfig(
        settle_interval_s=(
            stored.settle_interval_s
            if payload.settle_interval_s is None
            else payload.settle_interval_s
        ),
        admission_margin_w=(
            stored.admission_margin_w
            if payload.admission_margin_w is None
            else payload.admission_margin_w
        ),
        hard_deficit_w=(
            stored.hard_deficit_w
            if payload.hard_deficit_w is None
            else payload.hard_deficit_w
        ),
    )
    try:
        with recorded_edit("coordinator"):
            save_boost_config(config)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️  Failed to save boost coordinator: %s", exc)
        raise HTTPException(status_code=500, detail=f"failed to save: {redact(exc)}")
    return _boost_coordinator_payload(config)


def _schedule_payload(entries: List[ScheduleEntry]) -> Dict[str, Any]:
    """The schedule summary plus every entry, shared by the GET and PUT responses."""
    now = datetime.now(HOME_TZ)
    return {**_schedule_summary(entries), "entries": [_entry_payload(e, now) for e in entries]}


@router.get("/api/units/{unit_id}/schedule")
async def get_schedule(unit_id: str) -> Dict[str, Any]:
    return _schedule_payload(load_schedules().get(unit_id, []))


@router.put("/api/units/{unit_id}/schedule")
async def update_schedule(unit_id: str, request: Request) -> Dict[str, Any]:
    try:
        body = await limited_json(request, MAX_SCHEDULE_BYTES)
        coerced = _coerce_schedule_entries(body)
        with recorded_edit("schedule", unit_id):
            entries = set_schedules(unit_id, coerced)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️  Failed to save schedule for %s: %s", unit_id, exc)
        raise HTTPException(status_code=500, detail=f"failed to save schedule: {redact(exc)}")

    return _schedule_payload(entries)

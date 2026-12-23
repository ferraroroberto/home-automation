"""
MELCloud Home client
=====================
Non-UI core: authenticate with **MELCloud Home** (the new Mitsubishi
Electric platform), read live unit state, and write control commands
(power / mode / target temperature / fan speed).

The unit migrated from classic MELCloud (``app.melcloud.com``, served by
``pymelcloud``) to MELCloud Home, which is a different API.  This module
wraps ``aiomelcloudhome`` — a pure-async HTTP client that performs the
PKCE login flow with no browser dependency.

Consumed by the FastAPI + PWA webapp (``app/webapp/``, via
``app/webapp/routers/home/units.py``), the CLI (``src/list_devices.py``),
and the throwaway Streamlit spike (``spike/streamlit_app.py``) so auth
+ fetch + write logic lives in exactly one place.  Every call
authenticates fresh and tears the session down — simple and stateless.
A future load-balancer should hold one long-lived client and refresh the
token rather than re-login per call.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from aiomelcloudhome import (
    ATAFanSpeed,
    ATAOperationMode,
    ATAUnit,
    ATAVaneHorizontal,
    ATAVaneVertical,
    MELCloudHome,
    UserContext,
)
from dotenv import load_dotenv

from src.devices.actuation_guard import refuse_if_blocked

logger = logging.getLogger("melcloud")

# Fan speeds offered for selection: "Auto" plus the unit's numbered speeds.
_FAN_SPEED_NAMES = [
    ATAFanSpeed.ONE,
    ATAFanSpeed.TWO,
    ATAFanSpeed.THREE,
    ATAFanSpeed.FOUR,
    ATAFanSpeed.FIVE,
]


class MelCloudConfigError(RuntimeError):
    """Raised when required MELCloud credentials are missing."""


class DeviceNotFoundError(RuntimeError):
    """Raised when a write targets a unit id that no longer exists."""


@dataclass
class DeviceInfo:
    """Flattened snapshot of a single MELCloud Home air-to-air unit.

    Copied out of the live ``aiomelcloudhome`` models so the client/
    session can be closed before the data is handed back.  The
    ``operation_modes`` / ``fan_speeds`` / ``temp_ranges`` fields drive
    the control widgets.
    """

    unit_id: str
    name: str
    building: str
    power: Optional[bool]
    operation_mode: Optional[str]
    room_temperature: Optional[float]
    set_temperature: Optional[float]
    fan_speed: Optional[str]
    # Cloud-side connectivity of the unit's WiFi adapter, from the raw
    # ``isConnected`` flag (see ``_connectivity_map``).  Defaults to ``True``
    # so an unknown/absent flag never locks the UI out of a working unit.
    reachable: bool = True
    # Fan speed the unit itself reports (``ActualFanSpeed``), unlike ``power``
    # and ``fan_speed``, which echo the cloud-side request; ``Off`` on a unit
    # that reads ``power=True`` means it is not actually running.
    actual_fan_speed: Optional[str] = None
    operation_modes: List[str] = field(default_factory=list)
    fan_speeds: List[str] = field(default_factory=list)
    temp_step: float = 0.5
    # mode name -> (min, max) target-temperature range for that mode.
    temp_ranges: Dict[str, Tuple[float, float]] = field(default_factory=dict)
    # Vane (air-direction) state. Directions are ``None`` when the unit
    # has no controllable vane; the ``*_options`` lists drive the
    # detail-modal selectors and ``has_vane_*`` gates whether to show them.
    vane_vertical: Optional[str] = None
    vane_horizontal: Optional[str] = None
    vane_vertical_options: List[str] = field(default_factory=list)
    vane_horizontal_options: List[str] = field(default_factory=list)
    has_vane_vertical: bool = False
    has_vane_horizontal: bool = False


def _load_credentials() -> tuple[str, str]:
    """Read MELCLOUD_EMAIL / MELCLOUD_PASSWORD from the environment (.env)."""
    load_dotenv()
    email = os.getenv("MELCLOUD_EMAIL")
    password = os.getenv("MELCLOUD_PASSWORD")
    if not email or not password:
        raise MelCloudConfigError(
            "Missing credentials. Copy .env.example to .env and set "
            "MELCLOUD_EMAIL and MELCLOUD_PASSWORD (your MELCloud Home login)."
        )
    return email, password


def _available_modes(unit: ATAUnit) -> List[str]:
    """Derive selectable operation modes from the unit's capabilities."""
    caps = unit.capabilities
    if caps is None:
        modes = [m.value for m in ATAOperationMode]
    else:
        modes = [ATAOperationMode.HEAT.value]  # heat is always supported
        if caps.has_cool_operation_mode:
            modes.append(ATAOperationMode.COOL.value)
        if caps.has_auto_operation_mode:
            modes.append(ATAOperationMode.AUTOMATIC.value)
        if caps.has_dry_operation_mode:
            modes.append(ATAOperationMode.DRY.value)
        if caps.has_fan_operation_mode:
            modes.append(ATAOperationMode.FAN.value)
    # Make sure the current mode is always selectable.
    if unit.operation_mode is not None and unit.operation_mode.value not in modes:
        modes.append(unit.operation_mode.value)
    return modes


def _available_fan_speeds(unit: ATAUnit) -> List[str]:
    """Derive selectable fan speeds: Auto + the unit's numbered speeds."""
    caps = unit.capabilities
    count = caps.number_of_fan_speeds if caps and caps.number_of_fan_speeds else 5
    speeds = [ATAFanSpeed.AUTO.value] + [s.value for s in _FAN_SPEED_NAMES[:count]]
    if unit.set_fan_speed is not None and unit.set_fan_speed.value not in speeds:
        speeds.append(unit.set_fan_speed.value)
    return speeds


def _vane_vertical_options(unit: ATAUnit) -> List[str]:
    """Selectable vertical vane directions (the full enum), with the
    current value always kept selectable."""
    options = [v.value for v in ATAVaneVertical]
    current = unit.vane_vertical_direction
    if current is not None and current.value not in options:
        options.append(current.value)
    return options


def _vane_horizontal_options(unit: ATAUnit) -> List[str]:
    """Selectable horizontal vane directions (the full enum), with the
    current value always kept selectable."""
    options = [v.value for v in ATAVaneHorizontal]
    current = unit.vane_horizontal_direction
    if current is not None and current.value not in options:
        options.append(current.value)
    return options


def _temp_ranges(unit: ATAUnit) -> Dict[str, Tuple[float, float]]:
    """Map each temperature-bearing mode to its (min, max) target range."""
    caps = unit.capabilities
    if caps is None:
        return {}
    ranges: Dict[str, Tuple[float, float]] = {}
    if caps.min_temp_heat is not None and caps.max_temp_heat is not None:
        ranges[ATAOperationMode.HEAT.value] = (caps.min_temp_heat, caps.max_temp_heat)
    if caps.min_temp_cool is not None and caps.max_temp_cool is not None:
        cool = (caps.min_temp_cool, caps.max_temp_cool)
        ranges[ATAOperationMode.COOL.value] = cool
        ranges[ATAOperationMode.DRY.value] = cool  # dry shares the cool range
    if caps.min_temp_auto is not None and caps.max_temp_auto is not None:
        ranges[ATAOperationMode.AUTOMATIC.value] = (caps.min_temp_auto, caps.max_temp_auto)
    return ranges


def _connectivity_map(raw: Dict[str, object]) -> Dict[str, bool]:
    """Map ``unit id -> isConnected`` from a raw ``/context`` payload.

    The MELCloud Home API reports each unit's adapter connectivity as an
    explicit ``isConnected`` boolean, a sibling of ``rssi`` / ``isInError``.
    ``aiomelcloudhome``'s ``ATAUnit`` model drops the field entirely (its
    ``_from_api`` validator rebuilds the dict without it), so it has to be
    read off the raw JSON.  A unit missing the key is omitted, and callers
    fall back to "reachable" — never silently disable a working unit.
    """
    connectivity: Dict[str, bool] = {}
    buildings = list(raw.get("buildings") or []) + list(raw.get("guestBuildings") or [])
    for building in buildings:
        if not isinstance(building, dict):
            continue
        for unit in building.get("airToAirUnits") or []:
            if not isinstance(unit, dict) or "isConnected" not in unit:
                continue
            connectivity[str(unit.get("id"))] = bool(unit["isConnected"])
    return connectivity


async def _fetch_context(client: MELCloudHome) -> Tuple[UserContext, Dict[str, bool]]:
    """Read ``/context`` once, returning the typed model **and** connectivity.

    ``client.get_context()`` is exactly ``UserContext.model_validate(await
    self._request("/context"))``, so doing the two steps here costs no extra
    HTTP round-trip while keeping access to the raw ``isConnected`` flag the
    model discards.  If the library ever renames that internal, fall back to
    the public call and treat every unit as reachable rather than failing the
    whole fetch over a presentational flag.
    """
    try:
        raw = await client._request("/context")  # noqa: SLF001
    except AttributeError:  # pragma: no cover — library internals moved
        logger.warning(
            "⚠️  aiomelcloudhome._request unavailable; "
            "unit connectivity will be reported as reachable"
        )
        return await client.get_context(), {}
    return UserContext.model_validate(raw), _connectivity_map(raw)


def _snapshot(unit: ATAUnit, building: str, reachable: bool = True) -> DeviceInfo:
    """Copy the fields of interest out of a live ATA unit."""
    caps = unit.capabilities
    step = 0.5 if (caps and caps.has_half_degree_increments) else 1.0
    has_vert = bool(caps.has_vane_vertical) if caps else False
    has_horiz = bool(caps.has_vane_horizontal) if caps else False
    return DeviceInfo(
        unit_id=unit.id,
        name=unit.name,
        building=building,
        power=unit.power,
        operation_mode=unit.operation_mode.value if unit.operation_mode else None,
        room_temperature=unit.room_temperature,
        set_temperature=unit.set_temperature,
        fan_speed=unit.set_fan_speed.value if unit.set_fan_speed else None,
        reachable=reachable,
        actual_fan_speed=unit.actual_fan_speed.value if unit.actual_fan_speed else None,
        operation_modes=_available_modes(unit),
        fan_speeds=_available_fan_speeds(unit),
        temp_step=step,
        temp_ranges=_temp_ranges(unit),
        vane_vertical=(
            unit.vane_vertical_direction.value
            if unit.vane_vertical_direction
            else None
        ),
        vane_horizontal=(
            unit.vane_horizontal_direction.value
            if unit.vane_horizontal_direction
            else None
        ),
        vane_vertical_options=_vane_vertical_options(unit) if has_vert else [],
        vane_horizontal_options=(
            _vane_horizontal_options(unit) if has_horiz else []
        ),
        has_vane_vertical=has_vert,
        has_vane_horizontal=has_horiz,
    )


# Last-seen reachability per unit id, so the breadcrumb below fires on the
# edge rather than on every poll.  The webapp polls /api/units every 30s, and a
# unit can stay down for days — a per-poll warning would bury the log in
# thousands of identical lines and make the one that matters unfindable.
_last_reachable: Dict[str, bool] = {}


def _log_reachability_changes(devices: List[DeviceInfo]) -> None:
    """Warn once when a unit drops offline, and once when it comes back.

    The first sighting of an already-offline unit warns too — otherwise a unit
    that was down before this process started would never be mentioned at all.
    """
    for device in devices:
        was = _last_reachable.get(device.unit_id)
        first_sighting = was is None
        if device.reachable == was:
            continue
        if not device.reachable:
            logger.warning(
                "⚠️  Unit '%s' is offline — its controls are disabled", device.name
            )
        elif not first_sighting:
            logger.info("✅ Unit '%s' is reachable again", device.name)
        _last_reachable[device.unit_id] = device.reachable


async def fetch_devices() -> List[DeviceInfo]:
    """Authenticate and return a flattened snapshot of every ATA unit."""
    email, password = _load_credentials()

    devices: List[DeviceInfo] = []
    logger.info("ℹ️ Authenticating with MELCloud Home as %s", email)
    async with MELCloudHome(username=email, password=password) as client:
        context, connectivity = await _fetch_context(client)
        for building in context.buildings:
            for unit in building.air_to_air_units:
                devices.append(
                    _snapshot(unit, building.name, connectivity.get(unit.id, True))
                )

    _log_reachability_changes(devices)
    logger.info("✅ Fetched %d unit(s)", len(devices))
    return devices


async def set_device_state(
    unit_id: str,
    *,
    power: Optional[bool] = None,
    operation_mode: Optional[str] = None,
    set_temperature: Optional[float] = None,
    fan_speed: Optional[str] = None,
    vane_vertical_direction: Optional[str] = None,
    vane_horizontal_direction: Optional[str] = None,
) -> DeviceInfo:
    """Write the supplied controls to one ATA unit and return its new state.

    Only the non-``None`` arguments are written.  Returns a fresh
    :class:`DeviceInfo` snapshot read back after the command.

    ``set_temperature`` is clamped to the unit's per-mode ``temp_ranges``
    before the write reaches ``control_ata_unit`` so hardware never receives
    an out-of-range setpoint.  The effective mode for the range lookup is the
    requested ``operation_mode`` when supplied, falling back to the unit's
    current mode read from the pre-write state.
    """
    refuse_if_blocked(f"MELCloud set_device_state {unit_id}")
    email, password = _load_credentials()

    mode_enum = ATAOperationMode(operation_mode) if operation_mode else None
    fan_enum = ATAFanSpeed(fan_speed) if fan_speed else None
    vane_vert_enum = (
        ATAVaneVertical(vane_vertical_direction)
        if vane_vertical_direction
        else None
    )
    vane_horiz_enum = (
        ATAVaneHorizontal(vane_horizontal_direction)
        if vane_horizontal_direction
        else None
    )

    async with MELCloudHome(username=email, password=password) as client:
        # Pre-read: locate the unit and derive per-mode temp bounds for clamping.
        pre_context, _ = await _fetch_context(client)
        target_unit: Optional[ATAUnit] = None
        for building in pre_context.buildings:
            for unit in building.air_to_air_units:
                if unit.id == unit_id:
                    target_unit = unit
                    break
            if target_unit is not None:
                break

        if target_unit is None:
            raise DeviceNotFoundError(f"No unit with id {unit_id}")

        # Clamp set_temperature to the per-mode bounds before writing.
        if set_temperature is not None:
            effective_mode = operation_mode or (
                target_unit.operation_mode.value
                if target_unit.operation_mode
                else None
            )
            ranges = _temp_ranges(target_unit)
            if effective_mode and effective_mode in ranges:
                lo, hi = ranges[effective_mode]
                clamped = max(lo, min(hi, set_temperature))
                if clamped != set_temperature:
                    logger.info(
                        "ℹ️ Clamped set_temperature %.1f → %.1f "
                        "for mode %s (range %.0f–%.0f °C)",
                        set_temperature, clamped, effective_mode, lo, hi,
                    )
                set_temperature = clamped

        logger.info(
            "ℹ️ Writing power=%s mode=%s temp=%s fan=%s vert=%s horiz=%s "
            "to unit %s",
            power, operation_mode, set_temperature, fan_speed,
            vane_vertical_direction, vane_horizontal_direction, unit_id,
        )
        await client.control_ata_unit(
            unit_id,
            power=power,
            operation_mode=mode_enum,
            set_temperature=set_temperature,
            set_fan_speed=fan_enum,
            vane_vertical_direction=vane_vert_enum,
            vane_horizontal_direction=vane_horiz_enum,
        )

        # Read back so the caller sees the applied state.
        context, connectivity = await _fetch_context(client)
        for building in context.buildings:
            for unit in building.air_to_air_units:
                if unit.id == unit_id:
                    logger.info("✅ Applied changes to '%s'", unit.name)
                    return _snapshot(
                        unit, building.name, connectivity.get(unit.id, True)
                    )

    raise DeviceNotFoundError(f"No unit with id {unit_id}")

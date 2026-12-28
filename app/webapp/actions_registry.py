"""``action_id`` -> existing device-control call, for the generic actions alias endpoint.

A single stable ``POST /api/actions/{action_id}`` surface so an
external trigger (a Stream Deck button today, anything else later) doesn't
need to know each device family's own path/id shape. Deliberately thin —
every handler here is one call into an already-existing function
(``set_switch``, ``perform_manual_alarm_action``, ``HomeAssistantClient.call_service``),
never new device logic. Adding a new action is "add one registry entry", not
"write a new endpoint".

The alarm handlers go through ``perform_manual_alarm_action`` (shared with
``post_security_action``) rather than calling ``control_system`` bare, so a
Stream Deck arm/disarm has the same effect on presence automation and the
activity log as tapping the Security tab — not just the same panel state.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from app.webapp import automation, read_snapshot
from app.webapp.alarm_notify import perform_manual_alarm_action
from app.webapp.blind_schedules import settle_manual_move
from src.devices.hvac.ac_targets import (
    POWER_OFF,
    POWER_ON,
    TARGET_ALL,
    AcChange,
    AcTargetError,
    parse_power,
    plan_ac_changes,
    resolve_ac_target,
    unit_names,
    valid_ac_targets,
)
from src.devices.hvac.display_names import load_display_names
from src.devices.hvac.melcloud_client import DeviceInfo, fetch_devices, set_device_state
from src.devices.tuya.blind_automation import move_blinds
from src.devices.tuya.blind_targets import (
    TARGET_KITCHEN,
    BlindTargetError,
    blind_names,
    resolve_blind_target,
    valid_targets,
)
from src.devices.tuya.tuya_client import set_switch
from src.pools import ON_DEMAND, run_in
from src.quick_action_config import (
    QuickActionsConfig,
    load_quick_actions_config,
    require_ac_climate_entity,
    require_kitchen_blind_device_ids,
    require_plug_device_id,
    warn_missing_quick_action_keys,
)
from src.security.risco_client import ACTIONS as _ALARM_ACTIONS
from src.security.risco_client import fetch_security_state
from src.security.security_display_names import load_security_display_names
from src.voice.ha_client import HomeAssistantClient

logger = logging.getLogger(__name__)

# The bound plug device id + climate entity are household-identifying and
# live in gitignored config/quick_actions.json instead — there
# is still no UI for re-pointing an action, so edit that file directly if the
# bound device/entity changes. Read fresh in each handler (not captured at
# creation) so tests can monkeypatch this module attribute per-case.
_quick_actions_config: QuickActionsConfig = load_quick_actions_config()

# HA's own MELCloud integration exposes one climate.* entity per room
# (independent of this repo's src/devices/hvac/melcloud_client.py, which is a separate
# integration against the same units). Confirmed reachable + controllable
# when first wired up — but only via ``climate.set_hvac_mode``:
# ``climate.turn_on``/``turn_off`` 500 on this integration (live-tested
# against the real device), so on/off is modelled as a fixed hvac_mode
# target rather than the generic turn_on/turn_off service.
_AC_ON_MODE = "cool"  # this button's fixed "on" target; edit here to change it
_AC_OFF_MODE = "off"


class BlindMoveError(RuntimeError):
    """Every blind of a group action failed its first attempt."""


class AcWriteError(RuntimeError):
    """Every unit of an air-conditioning action refused its write."""


class ActionArgumentError(ValueError):
    """An action that takes no arguments was given one."""


# ``(actor, session, args)``: ``args`` is the request's JSON object body, ``{}`` when it sent none.
Handler = Callable[
    [str, Optional[aiohttp.ClientSession], Dict[str, Any]], Awaitable[Dict[str, Any]]
]


async def _plug_action(device_id: str, on: bool) -> Dict[str, Any]:
    try:
        await run_in(ON_DEMAND, set_switch, device_id, on)
    finally:
        read_snapshot.invalidate("tuya")  # /api/tuya refetches on its next read
    return {"device_id": device_id, "switch_on": on}


def _make_plug_handler(on: bool) -> Handler:
    async def _handler(
        _actor: str, _session: Optional[aiohttp.ClientSession], _args: Dict[str, Any]
    ) -> Dict[str, Any]:
        device_id = require_plug_device_id(_quick_actions_config)
        return await _plug_action(device_id, on)

    return _handler


def _make_alarm_handler(action: str) -> Handler:
    async def _handler(
        actor: str, _session: Optional[aiohttp.ClientSession], _args: Dict[str, Any]
    ) -> Dict[str, Any]:
        try:
            state = await perform_manual_alarm_action(action, actor)
        finally:
            # /api/security refetches on its next read either way — the
            # panel may have taken the command even on a failed confirmation.
            read_snapshot.invalidate("security", "security_events")
        return {"action": action, "mode": state.mode, "label": state.label}

    return _handler


async def _alarm_status(
    _actor: str, _session: Optional[aiohttp.ClientSession], args: Dict[str, Any]
) -> Dict[str, Any]:
    """The panel's mode and label and the zones now triggered, through the snapshot ``/api/security`` reads.

    Read-only: it never reaches ``perform_manual_alarm_action``, so it records no
    manual alarm entry and leaves the presence engine alone. The cloud state
    carries no open flag per zone, so "triggered" is the only zone state reported.
    """
    if args:
        raise ActionArgumentError(
            f"unexpected argument(s): {', '.join(sorted(args))}; alarm_status takes none"
        )
    state = await read_snapshot.read_fresh("security", fetch_security_state)
    names = load_security_display_names()
    return {
        "mode": state.mode,
        "label": state.label,
        "reachable": state.reachable,
        "triggered_zones": [names.get(str(z.id)) or z.name for z in state.zones if z.triggered],
    }


def _power_word(power: Optional[bool]) -> Optional[str]:
    """``on`` / ``off`` as the ``ac`` action spells them; ``None`` when the unit reports none."""
    return None if power is None else (POWER_ON if power else POWER_OFF)


async def _ac_status(
    _actor: str, _session: Optional[aiohttp.ClientSession], args: Dict[str, Any]
) -> Dict[str, Any]:
    """Every air-conditioning unit's power, mode and temperatures, from the snapshot ``/api/units`` reads.

    Read-only: it reaches no ``set_device_state``, so it never sends a command to a unit.
    A figure the unit does not report is ``None``, never a guess.
    """
    if args:
        raise ActionArgumentError(
            f"unexpected argument(s): {', '.join(sorted(args))}; ac_status takes none"
        )
    devices = await read_snapshot.read_fresh("units", fetch_devices)
    names = unit_names(devices, load_display_names())
    return {
        "units": [
            {
                "name": names[d.unit_id],
                "power": _power_word(d.power),
                "mode": d.operation_mode,
                "target_temperature": d.set_temperature,
                "room_temperature": d.room_temperature,
                "reachable": d.reachable,
            }
            for d in devices
        ]
    }


def _make_ac_handler(hvac_mode: str) -> Handler:
    async def _handler(
        _actor: str, session: aiohttp.ClientSession, _args: Dict[str, Any]
    ) -> Dict[str, Any]:
        entity_id = require_ac_climate_entity(_quick_actions_config)
        await HomeAssistantClient(session).call_service(
            "climate", "set_hvac_mode", entity_id, hvac_mode=hvac_mode
        )
        return {"entity_id": entity_id, "hvac_mode": hvac_mode}

    return _handler


_AC_ARGUMENTS = ("target", "power", "mode", "temperature")


def _ac_arguments(args: Dict[str, Any]) -> Dict[str, Any]:
    """The ``ac`` arguments, checked for shape; any argument it does not declare is refused."""
    extra = sorted(set(args) - set(_AC_ARGUMENTS))
    if extra:
        raise AcTargetError(
            f"unexpected argument(s): {', '.join(extra)}; accepted: {', '.join(_AC_ARGUMENTS)}"
        )
    mode = args.get("mode")
    if mode is not None and not (isinstance(mode, str) and mode.strip()):
        raise AcTargetError("'mode' must be a mode name")
    temperature = args.get("temperature")
    if temperature is not None and (isinstance(temperature, bool) or not isinstance(temperature, (int, float))):
        raise AcTargetError("'temperature' must be a number of degrees Celsius")
    return {**args, "power": parse_power(args.get("power"))}


async def _write_ac_change(change: AcChange) -> DeviceInfo:
    settings = {
        "operation_mode": change.operation_mode, "set_temperature": change.set_temperature
    }
    async with automation.manual_change(change.unit_id, power=change.power, **settings):
        return await set_device_state(change.unit_id, power=change.power, **settings)


async def _ac(
    _actor: str, _session: Optional[aiohttp.ClientSession], args: Dict[str, Any]
) -> Dict[str, Any]:
    settings = _ac_arguments(args)
    devices = await read_snapshot.read_fresh("units", fetch_devices)
    names = unit_names(devices, load_display_names())
    target = settings.get("target")
    if not isinstance(target, str) or not target.strip():
        valid = valid_ac_targets(names)
        raise AcTargetError(f"'target' is required; valid targets: {', '.join(valid)}", valid)
    unit_ids = resolve_ac_target(target, names)
    if not unit_ids:
        raise AcTargetError("no air-conditioning unit is set up")
    changes = plan_ac_changes(
        devices, names, unit_ids, settings["power"], settings.get("mode"), settings.get("temperature")
    )
    try:
        results = await asyncio.gather(
            *(_write_ac_change(c) for c in changes),
            return_exceptions=True,
        )
    finally:
        read_snapshot.invalidate("units")  # the next read shows what each unit took
    errors = [r for r in results if isinstance(r, BaseException)]
    for error in errors:
        logger.warning("⚠️ ac action: a unit did not take the change: %s", error)
    if errors and len(errors) == len(changes):
        raise AcWriteError(f"{len(errors)} of {len(changes)} unit(s) did not answer: {errors[0]}")
    return {
        "target": target,
        "units": [c.name for c, r in zip(changes, results) if not isinstance(r, BaseException)],
        "changed": len(changes) - len(errors),
        "failed": len(errors),
    }


def _ac_settings_hint(devices: List[DeviceInfo]) -> Dict[str, str]:
    """What the units accept, as the descriptions the manifest gives the voice assistant."""
    modes = sorted({m for d in devices for m in d.operation_modes})
    ranges: Dict[str, Any] = {}
    for d in devices:
        for mode, (lo, hi) in d.temp_ranges.items():
            old_lo, old_hi = ranges.get(mode, (lo, hi))
            ranges[mode] = (min(lo, old_lo), max(hi, old_hi))
    hint = {"mode": "", "temperature": ""}
    if modes:
        hint["mode"] = f" Valid modes: {', '.join(modes)}."
    if ranges:
        listed = "; ".join(f"{mode} {lo:g} to {hi:g}" for mode, (lo, hi) in sorted(ranges.items()))
        hint["temperature"] = f" Range by mode: {listed}."
    return hint


async def _ac_args_schema() -> Dict[str, Any]:
    """The ``ac`` arguments, listing the valid rooms, modes and ranges when they can be read."""
    try:
        devices = await read_snapshot.read_fresh("units", fetch_devices)
        targets = valid_ac_targets(unit_names(devices, load_display_names()))
        hints = _ac_settings_hint(devices)
    except Exception:  # noqa: BLE001 — the manifest still publishes without the unit names
        logger.warning("⚠️ ac manifest: could not read the units", exc_info=True)
        targets, hints = [], {"mode": "", "temperature": ""}
    listed = f" Valid targets: {', '.join(targets)}." if targets else ""
    return {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": f"'{TARGET_ALL}' for every unit, or the room name of one unit." + listed,
            },
            "power": {
                "type": "string",
                "enum": ["on", "off"],
                "description": (
                    "Turn the unit on or off. Leave out to keep it as it is, except that a mode or "
                    "temperature also turns an off unit on; an explicit 'off' always keeps it off."
                ),
            },
            "mode": {
                "type": "string",
                "description": "Operation mode to set. Leave out to keep the current one." + hints["mode"],
            },
            "temperature": {
                "type": "number",
                "description": "Target temperature in degrees Celsius, within the unit's range for the mode."
                + hints["temperature"],
            },
        },
        "required": ["target"],
        "additionalProperties": False,
    }


# The spoken direction of a blinds command, mapped to ``move_blinds``' own verb.
_BLIND_DIRECTIONS: Dict[str, str] = {"up": "open", "down": "close", "stop": "stop"}


def _blinds_arguments(args: Dict[str, Any]) -> tuple[str, str]:
    """The ``(target, move)`` of the blinds action; any other argument is refused.

    ``action`` has no default: a call that names no direction would move the
    blinds somewhere nobody said, so it is refused with the valid values.
    """
    extra = sorted(set(args) - {"action", "target"})
    if extra:
        raise BlindTargetError(
            f"unexpected argument(s): {', '.join(extra)}; only 'action' and 'target' are accepted"
        )
    directions = list(_BLIND_DIRECTIONS)
    action = args.get("action")
    key = action.strip().casefold() if isinstance(action, str) else ""
    if key not in _BLIND_DIRECTIONS:
        shown = f"'{action}' is not a valid action" if key else "'action' is required"
        raise BlindTargetError(f"{shown}; valid actions: {', '.join(directions)}", directions)
    target = args.get("target")
    if not isinstance(target, str) or not target.strip():
        valid = valid_targets(blind_names(), _quick_actions_config.kitchen_blind_device_ids)
        raise BlindTargetError(f"'target' is required; valid targets: {', '.join(valid)}", valid)
    return target, _BLIND_DIRECTIONS[key]


async def _blinds_args_schema() -> Dict[str, Any]:
    """The ``blinds`` arguments, listing the valid targets when they can be read."""
    try:
        targets = valid_targets(blind_names(), _quick_actions_config.kitchen_blind_device_ids)
    except Exception:  # noqa: BLE001 — the manifest still publishes without the names
        logger.warning("⚠️ blinds manifest: could not read the blind names", exc_info=True)
        targets = []
    hint = f" Valid targets: {', '.join(targets)}." if targets else ""
    return {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(_BLIND_DIRECTIONS),
                "description": "'up' raises the blinds, 'down' lowers them, 'stop' halts them where they are.",
            },
            "target": {
                "type": "string",
                "description": "'all' for every blind, or the name of one blind or group." + hint,
            },
        },
        "required": ["action", "target"],
        "additionalProperties": False,
    }


async def _blinds(
    _actor: str, _session: Optional[aiohttp.ClientSession], args: Dict[str, Any]
) -> Dict[str, Any]:
    target, move = _blinds_arguments(args)
    kitchen_ids = _quick_actions_config.kitchen_blind_device_ids
    if target.strip().casefold() == TARGET_KITCHEN:
        # An unbound kitchen group is a config gap (503), not an unknown name.
        kitchen_ids = require_kitchen_blind_device_ids(_quick_actions_config)
    device_ids = resolve_blind_target(target, blind_names(), kitchen_ids)
    if not device_ids:
        raise BlindTargetError("no blind is set up to move")
    try:
        outcomes = await move_blinds(move, device_ids)
        await settle_manual_move(move, outcomes)
    finally:
        read_snapshot.invalidate("tuya")  # /api/tuya refetches on its next read
    failed = [o for o in outcomes if not o.ok and not o.superseded]
    if outcomes and len(failed) == len(outcomes):
        # Every blind missed the first attempt (retries run in the background),
        # so a spoken "done" would be wrong: surface it as an error.
        raise BlindMoveError(f"{len(failed)} of {len(outcomes)} blind(s) did not answer, retrying")
    return {"action": move, "target": target, "moved": len(outcomes) - len(failed), "failed": len(failed)}


ACTIONS: Dict[str, Handler] = {
    "plug_on": _make_plug_handler(True),
    "plug_off": _make_plug_handler(False),
    "ac_on": _make_ac_handler(_AC_ON_MODE),
    "ac_off": _make_ac_handler(_AC_OFF_MODE),
    "ac": _ac,
    "blinds": _blinds,
    **{f"alarm_{action}": _make_alarm_handler(action) for action in _ALARM_ACTIONS},
    "alarm_status": _alarm_status,
    "ac_status": _ac_status,
}

# Actions that only read: the manifest publishes them as ``read`` capabilities
# and ``GET /api/actions/{id}`` serves them, so the voice flow runs them without
# its armed window and read-back. ``POST`` on one is refused.
READ_ACTIONS = frozenset({"alarm_status", "ac_status"})

# One line per action, spoken to the owner by a voice assistant before it
# runs: ``GET /api/capabilities`` publishes them, and an action missing here
# fails ``tests/api/test_actions.py``, so a new action brings its wording.
_ALARM_DESCRIPTIONS = {
    "disarm": "Disarm the alarm.",
    "arm": "Arm the whole alarm.",
    "partial": "Arm the alarm in partial mode.",
    "perimeter": "Arm the alarm's perimeter only.",
}
DESCRIPTIONS: Dict[str, str] = {
    "plug_on": "Turn the quick-action smart plug on.",
    "plug_off": "Turn the quick-action smart plug off.",
    "ac_on": "Turn the quick-action air conditioner on, in cooling mode.",
    "ac_off": "Turn the quick-action air conditioner off.",
    "ac": "Control one room's air conditioner, or all of them: on or off, with an optional mode and temperature. Needs a target.",
    "blinds": "Raise, lower or stop the blinds: all of them, the kitchen ones, or one blind by name. Needs an action (up, down or stop) and a target.",
    **{f"alarm_{action}": _ALARM_DESCRIPTIONS.get(action, "") for action in _ALARM_ACTIONS},
    "alarm_status": "Say what state the alarm is in, and which zones are triggered. Changes nothing.",
    "ac_status": "Say, for each room's air conditioner, whether it is on, its mode, its target temperature and the room temperature. Changes nothing.",
}


# An action that takes arguments publishes its JSON Schema here, built on each
# manifest read so it can name what is valid now; every other action takes none.
ARG_SCHEMAS: Dict[str, Callable[[], Awaitable[Dict[str, Any]]]] = {
    "ac": _ac_args_schema,
    "blinds": _blinds_args_schema,
}


def warn_unconfigured_quick_actions() -> None:
    """Boot-time check of the bindings the handlers above will actually use."""
    warn_missing_quick_action_keys(_quick_actions_config)

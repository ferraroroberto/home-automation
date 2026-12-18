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

import logging
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp

from app.webapp import read_snapshot
from app.webapp.alarm_notify import perform_manual_alarm_action
from app.webapp.blind_schedules import settle_manual_move
from src.devices.blind_automation import move_blinds
from src.devices.tuya_client import set_switch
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
from src.voice.ha_client import HomeAssistantClient

logger = logging.getLogger(__name__)

# The bound plug device id + climate entity are household-identifying and
# live in gitignored config/quick_actions.json instead — there
# is still no UI for re-pointing an action, so edit that file directly if the
# bound device/entity changes. Read fresh in each handler (not captured at
# creation) so tests can monkeypatch this module attribute per-case.
_quick_actions_config: QuickActionsConfig = load_quick_actions_config()

# HA's own MELCloud integration exposes one climate.* entity per room
# (independent of this repo's src/devices/melcloud_client.py, which is a separate
# integration against the same units). Confirmed reachable + controllable
# when first wired up — but only via ``climate.set_hvac_mode``:
# ``climate.turn_on``/``turn_off`` 500 on this integration (live-tested
# against the real device), so on/off is modelled as a fixed hvac_mode
# target rather than the generic turn_on/turn_off service.
_AC_ON_MODE = "cool"  # this button's fixed "on" target; edit here to change it
_AC_OFF_MODE = "off"


class BlindMoveError(RuntimeError):
    """Every blind of a group action failed its first attempt."""


Handler = Callable[[str, Optional[aiohttp.ClientSession]], Awaitable[Dict[str, Any]]]


async def _plug_action(device_id: str, on: bool) -> Dict[str, Any]:
    try:
        await run_in(ON_DEMAND, set_switch, device_id, on)
    finally:
        read_snapshot.invalidate("tuya")  # /api/tuya refetches on its next read
    return {"device_id": device_id, "switch_on": on}


def _make_plug_handler(on: bool) -> Handler:
    async def _handler(_actor: str, _session: Optional[aiohttp.ClientSession]) -> Dict[str, Any]:
        device_id = require_plug_device_id(_quick_actions_config)
        return await _plug_action(device_id, on)

    return _handler


def _make_alarm_handler(action: str) -> Handler:
    async def _handler(actor: str, _session: Optional[aiohttp.ClientSession]) -> Dict[str, Any]:
        try:
            state = await perform_manual_alarm_action(action, actor)
        finally:
            # /api/security refetches on its next read either way — the
            # panel may have taken the command even on a failed confirmation.
            read_snapshot.invalidate("security")
        return {"action": action, "mode": state.mode, "label": state.label}

    return _handler


def _make_ac_handler(hvac_mode: str) -> Handler:
    async def _handler(_actor: str, session: aiohttp.ClientSession) -> Dict[str, Any]:
        entity_id = require_ac_climate_entity(_quick_actions_config)
        await HomeAssistantClient(session).call_service(
            "climate", "set_hvac_mode", entity_id, hvac_mode=hvac_mode
        )
        return {"entity_id": entity_id, "hvac_mode": hvac_mode}

    return _handler


async def _kitchen_blinds_up(_actor: str, _session: Optional[aiohttp.ClientSession]) -> Dict[str, Any]:
    device_ids = list(require_kitchen_blind_device_ids(_quick_actions_config))
    try:
        outcomes = await move_blinds("open", device_ids)
        await settle_manual_move("open", outcomes)
    finally:
        read_snapshot.invalidate("tuya")  # /api/tuya refetches on its next read
    failed = [o for o in outcomes if not o.ok and not o.superseded]
    if outcomes and len(failed) == len(outcomes):
        # Every blind missed the first attempt (retries run in the background),
        # so a spoken "done" would be wrong: surface it as an error.
        raise BlindMoveError(f"{len(failed)} of {len(outcomes)} blind(s) did not answer, retrying")
    return {"action": "open", "moved": len(outcomes) - len(failed), "failed": len(failed)}


ACTIONS: Dict[str, Handler] = {
    "plug_on": _make_plug_handler(True),
    "plug_off": _make_plug_handler(False),
    "ac_on": _make_ac_handler(_AC_ON_MODE),
    "ac_off": _make_ac_handler(_AC_OFF_MODE),
    "kitchen_blinds_up": _kitchen_blinds_up,
    **{f"alarm_{action}": _make_alarm_handler(action) for action in _ALARM_ACTIONS},
}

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
    "kitchen_blinds_up": "Raise the kitchen blinds.",
    **{f"alarm_{action}": _ALARM_DESCRIPTIONS.get(action, "") for action in _ALARM_ACTIONS},
}


def warn_unconfigured_quick_actions() -> None:
    """Boot-time check of the bindings the handlers above will actually use."""
    warn_missing_quick_action_keys(_quick_actions_config)

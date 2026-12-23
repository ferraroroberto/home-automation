"""Loading an AC preset: the settings, the units and the engine, in one step.

The engine is held between two ticks for the whole load, so it never steers or
fires with half of each plan. With the engine off, as in a worktree or a test,
a load only writes the settings: schedules would not run there either, so no
unit is switched.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import List

from app.webapp import automation
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

logger = logging.getLogger(__name__)


class UnitsUnreadableError(RuntimeError):
    """The units' live state could not be read, so nothing was loaded."""


@dataclass(frozen=True)
class LoadResult:
    """What a load did, or would do, to the units."""

    switches: List[presets.UnitSwitch]
    #: Unit ids whose command was refused; the settings are in use all the same.
    failed: List[str]
    engine_running: bool


async def _read_units() -> List[DeviceInfo]:
    try:
        return await automation.fetch_units()
    except Exception as exc:  # noqa: BLE001 — any cloud failure means "state unknown"
        raise UnitsUnreadableError(f"the AC units could not be read: {exc}") from exc


async def preview(preset_id: str) -> LoadResult:
    """The units a load of this preset would switch now."""
    settings = presets.load_store().get(preset_id).settings
    if not automation.engine_running():
        return LoadResult([], [], engine_running=False)
    units = await _read_units()
    return LoadResult(
        presets.plan_switches(settings, units, datetime.now(HOME_TZ)), [], engine_running=True
    )


async def load(preset_id: str) -> LoadResult:
    """Put a preset in use and bring every unit to where its plan has it now."""
    settings = presets.load_store().get(preset_id).settings
    async with automation.engine_paused() as engine:
        if engine is None:
            presets.record_load(presets.load_preset(preset_id), [], [])
            return LoadResult([], [], engine_running=False)
        # Read first: units that cannot be read leave the old plan untouched.
        units = await _read_units()
        stopped = await automation.stop_checks(engine)
        try:
            if stopped:  # a check may have been half way through a power cycle
                units = await _read_units()
            # No await from here to the write: an entry falling due in between
            # would belong to neither plan.
            now = datetime.now(HOME_TZ)
            switches = presets.plan_switches(settings, units, now)
            loaded = presets.load_preset(preset_id)
        except Exception:
            automation.resume_checks(engine)
            raise
        failed = await _switch(engine, switches)
        moved = {switch.unit.unit_id for switch in switches}
        for unit in units:
            if unit.unit_id in stopped - moved:
                entries = settings.schedules.get(unit.unit_id, [])
                automation.recheck(engine, unit, presets.due_entry(entries, now))
        automation.restart_fire_latch(engine, settings.schedules, now, failed)
        presets.record_load(loaded, switches, failed)
        return LoadResult(switches, failed, engine_running=True)


async def _switch(
    engine: automation._EngineState, switches: List[presets.UnitSwitch]
) -> List[str]:
    """Command each unit in turn; returns the ids of those that refused."""
    failed: List[str] = []
    for switch in switches:
        try:
            await automation.switch_unit(engine, switch.unit, switch.entry)
        except Exception as exc:  # noqa: BLE001 — one unit never stops the others
            logger.warning("⚠️ Preset load could not switch %s: %s", switch.unit.unit_id, exc)
            failed.append(switch.unit.unit_id)
    return failed

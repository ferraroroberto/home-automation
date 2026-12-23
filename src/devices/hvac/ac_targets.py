"""Which air-conditioning units a spoken target names, and the settings to write to each.

UI-free, so the voice action and any later caller resolve a target the same
way. Nothing is guessed: an unknown or shared name, an unsupported mode or a
temperature outside the unit's range raises :class:`AcTargetError` carrying
the valid choices, and the whole request is refused before any unit is touched.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

from src.devices.hvac.melcloud_client import DeviceInfo

TARGET_ALL = "all"
POWER_ON = "on"
POWER_OFF = "off"
POWER_CHOICES = (POWER_ON, POWER_OFF)


class AcTargetError(ValueError):
    """The target or a setting does not describe a change that can be made."""

    def __init__(self, message: str, valid: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.valid = list(valid)


@dataclass(frozen=True)
class AcChange:
    """The settings to write to one unit; ``None`` fields are left as they are."""

    unit_id: str
    name: str
    power: Optional[bool]
    operation_mode: Optional[str]
    set_temperature: Optional[float]


def _key(text: str) -> str:
    """The comparison form of a name: case and spacing never decide a match."""
    return " ".join(text.casefold().split())


def unit_names(devices: Sequence[DeviceInfo], overrides: Mapping[str, str]) -> Dict[str, str]:
    """``{unit_id: name}``: the owner's display-name override, else the unit's own name."""
    return {d.unit_id: (overrides.get(d.unit_id) or d.name or "").strip() for d in devices}


def valid_ac_targets(names: Mapping[str, str]) -> List[str]:
    """Every target that resolves: ``all``, then each named unit."""
    return [TARGET_ALL, *(name for name in names.values() if name)]


def resolve_ac_target(target: str, names: Mapping[str, str]) -> List[str]:
    """The unit ids ``target`` names; raises :class:`AcTargetError` otherwise."""
    wanted = _key(target)
    if wanted == TARGET_ALL:
        return list(names)
    matches = [unit_id for unit_id, name in names.items() if name and _key(name) == wanted]
    if len(matches) == 1:
        return matches
    valid = valid_ac_targets(names)
    reason = "is the name of more than one unit" if matches else "is not a known room"
    raise AcTargetError(f"'{target}' {reason}; valid targets: {', '.join(valid)}", valid)


def parse_power(power: Any) -> Optional[bool]:
    """``on`` / ``off`` (case ignored) as a bool; ``None`` when not given."""
    if power is None:
        return None
    if isinstance(power, str) and power.strip().casefold() in POWER_CHOICES:
        return power.strip().casefold() == POWER_ON
    raise AcTargetError(f"'power' must be one of: {', '.join(POWER_CHOICES)}", POWER_CHOICES)


def _resolve_mode(mode: str, device: DeviceInfo, name: str) -> str:
    wanted = _key(mode)
    for supported in device.operation_modes:
        if _key(supported) == wanted:
            return supported
    raise AcTargetError(
        f"'{name}' does not support mode '{mode}'; valid modes: {', '.join(device.operation_modes)}",
        device.operation_modes,
    )


def _check_temperature(temperature: float, mode: Optional[str], device: DeviceInfo, name: str) -> float:
    if mode is None:
        raise AcTargetError(f"'{name}' reports no mode, so no temperature range is known; give a 'mode' too")
    bounds = device.temp_ranges.get(mode)
    if bounds is None:
        with_range = sorted(device.temp_ranges)
        raise AcTargetError(
            f"'{name}' has no target temperature in {mode} mode; modes with one: {', '.join(with_range)}",
            with_range,
        )
    lo, hi = bounds
    if not lo <= temperature <= hi:
        raise AcTargetError(
            f"{temperature:g} °C is outside '{name}' range in {mode} mode; valid range: {lo:g} to {hi:g} °C"
        )
    step = device.temp_step
    # The unit rounds an off-step setpoint on its own, so say so instead of letting it.
    steps = (temperature - lo) / step if step else 0.0
    if abs(steps - round(steps)) > 1e-6:
        raise AcTargetError(f"{temperature:g} °C is not a multiple of {step:g} °C for '{name}'")
    return temperature


def plan_ac_changes(
    devices: Sequence[DeviceInfo],
    names: Mapping[str, str],
    unit_ids: Sequence[str],
    power: Optional[bool],
    mode: Optional[str],
    temperature: Optional[float],
) -> List[AcChange]:
    """One validated :class:`AcChange` per unit, or :class:`AcTargetError` for the first unit that cannot take it.

    Every unit is checked before any is written, so a refusal changes nothing.
    With ``power`` left out, a mode or temperature also switches an off unit on; an explicit
    ``power`` is never overridden.
    """
    if power is None and mode is None and temperature is None:
        raise AcTargetError("nothing to change; give at least one of 'power', 'mode' or 'temperature'")
    by_id = {d.unit_id: d for d in devices}
    changes: List[AcChange] = []
    for unit_id in unit_ids:
        device = by_id[unit_id]
        name = names.get(unit_id) or device.name
        resolved_mode = _resolve_mode(mode, device, name) if mode is not None else None
        if temperature is not None:
            # The unit keeps its own mode when none is asked for.
            _check_temperature(temperature, resolved_mode or device.operation_mode, device, name)
        unit_power = power
        if power is None and not device.power and (mode is not None or temperature is not None):
            unit_power = True
        changes.append(AcChange(unit_id, name, unit_power, resolved_mode, temperature))
    return changes

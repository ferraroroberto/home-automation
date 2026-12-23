"""Which blinds a spoken target names: every blind, the kitchen group, or one by name.

UI-free, so the voice action and any later caller resolve a target the same
way. A target is never guessed: an unknown or ambiguous one raises
:class:`BlindTargetError` carrying the valid targets, and nothing moves.
"""

from __future__ import annotations

from typing import Dict, List, Mapping, Sequence

from src.devices.tuya.tuya_client import list_devices
from src.devices.tuya.tuya_display_names import load_tuya_display_names

TARGET_ALL = "all"
TARGET_KITCHEN = "kitchen"


class BlindTargetError(ValueError):
    """The target (or the arguments around it) does not name a blind to move."""

    def __init__(self, message: str, valid: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.valid = list(valid)


def _key(text: str) -> str:
    """The comparison form of a name: case and spacing never decide a match."""
    return " ".join(text.casefold().split())


def blind_names() -> Dict[str, str]:
    """``{device_id: name}`` for every blind, in ``devices.json`` order.

    The name is the owner's display-name override, else the device's own.
    """
    overrides = load_tuya_display_names()
    names: Dict[str, str] = {}
    for info in list_devices():
        if info.cover_control_dps is None or not info.device_id or info.device_id in names:
            continue
        names[info.device_id] = (overrides.get(info.device_id) or info.name or "").strip()
    return names


def valid_targets(names: Mapping[str, str], kitchen_ids: Sequence[str]) -> List[str]:
    """Every target that resolves: ``all``, ``kitchen`` when bound, then each named blind."""
    targets = [TARGET_ALL]
    if kitchen_ids:
        targets.append(TARGET_KITCHEN)
    targets.extend(name for name in names.values() if name)
    return targets


def resolve_blind_target(
    target: str, names: Mapping[str, str], kitchen_ids: Sequence[str]
) -> List[str]:
    """The device ids ``target`` names; raises :class:`BlindTargetError` otherwise."""
    wanted = _key(target)
    if wanted == TARGET_ALL:
        return list(names)
    if wanted == TARGET_KITCHEN and kitchen_ids:
        return list(kitchen_ids)
    matches = [device_id for device_id, name in names.items() if name and _key(name) == wanted]
    if len(matches) == 1:
        return matches
    valid = valid_targets(names, kitchen_ids)
    reason = "is the name of more than one blind" if matches else "is not a known blind"
    raise BlindTargetError(f"'{target}' {reason}; valid targets: {', '.join(valid)}", valid)

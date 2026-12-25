"""Resolving a spoken air-conditioning target and validating the settings for each unit."""

from __future__ import annotations

from typing import Dict, List

import pytest

from src.devices.hvac.ac_targets import (
    AcTargetError,
    parse_power,
    plan_ac_changes,
    resolve_ac_target,
    unit_names,
    valid_ac_targets,
)
from src.devices.hvac.melcloud_client import DeviceInfo


def _unit(unit_id: str, name: str, **fields) -> DeviceInfo:
    base = dict(
        unit_id=unit_id, name=name, building="Fixture", power=False, operation_mode="Cool",
        room_temperature=24.0, set_temperature=24.0, fan_speed="Auto",
        operation_modes=["Heat", "Cool", "Fan"], temp_step=0.5,
        temp_ranges={"Heat": (10.0, 31.0), "Cool": (16.0, 31.0)},
    )
    return DeviceInfo(**{**base, **fields})


_DEVICES: List[DeviceInfo] = [
    _unit("u1", "Alpha"),
    _unit("u2", "Beta Room", temp_step=1.0, temp_ranges={"Cool": (18.0, 30.0)}, operation_modes=["Cool"]),
]
_NAMES: Dict[str, str] = unit_names(_DEVICES, {"u1": "Study"})


def test_a_display_name_override_wins_over_the_unit_name() -> None:
    assert _NAMES == {"u1": "Study", "u2": "Beta Room"}
    assert valid_ac_targets(_NAMES) == ["all", "Study", "Beta Room"]


def test_all_is_every_unit() -> None:
    assert resolve_ac_target("ALL", _NAMES) == ["u1", "u2"]


def test_a_name_matches_ignoring_case_and_spacing() -> None:
    assert resolve_ac_target("  beta   room ", _NAMES) == ["u2"]


def test_an_unknown_room_raises_with_the_valid_targets() -> None:
    with pytest.raises(AcTargetError) as err:
        resolve_ac_target("garage", _NAMES)
    assert err.value.valid == ["all", "Study", "Beta Room"]
    assert "garage" in str(err.value)


def test_a_name_shared_by_two_units_is_refused() -> None:
    with pytest.raises(AcTargetError, match="more than one"):
        resolve_ac_target("twin", {"a": "Twin", "b": "twin"})


def test_power_is_on_or_off_in_any_case() -> None:
    assert (parse_power("ON"), parse_power(" off "), parse_power(None)) == (True, False, None)
    with pytest.raises(AcTargetError, match="on, off"):
        parse_power("maybe")
    with pytest.raises(AcTargetError):
        parse_power(True)


def test_a_valid_change_carries_the_unit_spelling_of_the_mode() -> None:
    [change] = plan_ac_changes(_DEVICES, _NAMES, ["u1"], True, "heat", 21.5)
    assert (change.unit_id, change.power, change.operation_mode, change.set_temperature) == (
        "u1", True, "Heat", 21.5,
    )


def test_nothing_to_change_is_refused() -> None:
    with pytest.raises(AcTargetError, match="nothing to change"):
        plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, None, None)


def test_an_unsupported_mode_lists_the_unit_modes() -> None:
    with pytest.raises(AcTargetError) as err:
        plan_ac_changes(_DEVICES, _NAMES, ["u2"], None, "heat", None)
    assert err.value.valid == ["Cool"]
    assert "Beta Room" in str(err.value)


def test_a_temperature_out_of_range_names_the_valid_range() -> None:
    with pytest.raises(AcTargetError, match="16 to 31"):
        plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, None, 35.0)


def test_the_range_is_that_of_the_requested_mode_not_the_current_one() -> None:
    with pytest.raises(AcTargetError, match="10 to 31"):
        plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, "Heat", 5.0)
    assert plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, "Heat", 12.0)[0].set_temperature == 12.0


def test_a_mode_with_no_target_temperature_refuses_one() -> None:
    with pytest.raises(AcTargetError, match="no target temperature in Fan"):
        plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, "Fan", 22.0)


def test_a_temperature_off_the_unit_step_is_refused() -> None:
    with pytest.raises(AcTargetError, match="multiple of 1"):
        plan_ac_changes(_DEVICES, _NAMES, ["u2"], None, None, 21.5)


def test_one_unit_that_cannot_take_it_refuses_the_whole_group() -> None:
    with pytest.raises(AcTargetError):
        plan_ac_changes(_DEVICES, _NAMES, ["u1", "u2"], None, "Heat", None)


def test_a_temperature_on_an_off_unit_also_turns_it_on() -> None:
    [change] = plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, None, 24.0)
    assert (change.power, change.set_temperature) == (True, 24.0)


def test_a_mode_on_an_off_unit_also_turns_it_on() -> None:
    [change] = plan_ac_changes(_DEVICES, _NAMES, ["u1"], None, "Heat", None)
    assert (change.power, change.operation_mode) == (True, "Heat")


def test_a_temperature_on_an_on_unit_leaves_power_alone() -> None:
    on_unit = _unit("u3", "Gamma", power=True)
    [change] = plan_ac_changes([on_unit], {"u3": "Gamma"}, ["u3"], None, None, 24.0)
    assert change.power is None


def test_an_explicit_off_is_never_overridden() -> None:
    [change] = plan_ac_changes(_DEVICES, _NAMES, ["u1"], False, None, 24.0)
    assert change.power is False

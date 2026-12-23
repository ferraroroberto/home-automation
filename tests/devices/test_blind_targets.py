"""Resolving a spoken blind target: all, the kitchen group, or one blind by name."""

from __future__ import annotations

from typing import Dict

import pytest

from src.devices.tuya.blind_targets import (
    BlindTargetError,
    resolve_blind_target,
    valid_targets,
)

_NAMES: Dict[str, str] = {"id-1": "Alpha", "id-2": "Beta Room", "id-3": ""}
_KITCHEN = ("id-1", "id-2")


def test_all_is_every_blind_including_an_unnamed_one() -> None:
    assert resolve_blind_target("ALL", _NAMES, _KITCHEN) == ["id-1", "id-2", "id-3"]


def test_kitchen_is_the_bound_group() -> None:
    assert resolve_blind_target("Kitchen", _NAMES, _KITCHEN) == ["id-1", "id-2"]


def test_a_name_matches_ignoring_case_and_spacing() -> None:
    assert resolve_blind_target("  beta   room ", _NAMES, _KITCHEN) == ["id-2"]


def test_kitchen_is_not_a_valid_target_when_unbound() -> None:
    assert valid_targets(_NAMES, ()) == ["all", "Alpha", "Beta Room"]
    with pytest.raises(BlindTargetError) as err:
        resolve_blind_target("kitchen", _NAMES, ())
    assert err.value.valid == ["all", "Alpha", "Beta Room"]


def test_an_unknown_name_raises_with_the_valid_targets() -> None:
    with pytest.raises(BlindTargetError) as err:
        resolve_blind_target("nope", _NAMES, _KITCHEN)
    assert err.value.valid == ["all", "kitchen", "Alpha", "Beta Room"]
    assert "nope" in str(err.value)


def test_an_empty_target_never_matches_an_unnamed_blind() -> None:
    with pytest.raises(BlindTargetError):
        resolve_blind_target("", _NAMES, _KITCHEN)

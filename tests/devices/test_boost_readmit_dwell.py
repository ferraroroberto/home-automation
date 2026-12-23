"""A unit just shed from solar boost is not re-admitted until its dwell is over.

Without the dwell a unit whose own draw tips the house into import oscillates:
admitted, deficit-shed a minute later, surplus back, re-admitted one settle
interval after that. Every swing writes 22 → 18 → 22 °C to the unit. The engine
is driven through ``_coordinate_boost`` with the MELCloud write stubbed out, so
no real unit is touched.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

import pytest

import app.webapp.automation as hvac
from app.webapp.boost_transitions import Steerable
from src.devices.hvac.hvac_automation import BoostCoordinatorConfig, TempRule
from src.devices.hvac.melcloud_client import DeviceInfo

UID = "unit-upper"
DWELL_S = hvac.AutomationConfig().boost_readmit_dwell_s
SETTLE_S = 300


def _item(set_temperature: float) -> Steerable:
    unit = DeviceInfo(
        unit_id=UID, name="Upper", building="Home", power=True, operation_mode="Heat",
        room_temperature=20.0, set_temperature=set_temperature, fan_speed="Two",
    )
    rule = TempRule(enabled=True, heat_target=19.0, boost_enabled=True, boost_offset_c=3.0)
    return Steerable(unit=unit, rule=rule, target=19.0)


@pytest.fixture
def writes(monkeypatch) -> List[Dict[str, Any]]:
    """Record every setpoint write instead of sending it to MELCloud."""
    seen: List[Dict[str, Any]] = []

    async def fake_write(unit_id: str, **kwargs: Any) -> None:
        seen.append({"unit_id": unit_id, **kwargs})

    monkeypatch.setattr(hvac, "_write_unit", fake_write)
    monkeypatch.setattr(
        hvac, "load_boost_config",
        lambda: BoostCoordinatorConfig(settle_interval_s=SETTLE_S),
    )
    monkeypatch.setattr(hvac.telemetry, "record_event_quietly", lambda *a, **k: None)
    return seen


def _tick(
    state: "hvac._EngineState", writes: List[Dict[str, Any]],
    surplus_w: float, at: float, bucket: str,
) -> None:
    """One coordinator pass; the unit reads back the last setpoint written to it."""
    current = writes[-1]["set_temperature"] if writes else 18.0
    asyncio.run(hvac._coordinate_boost(
        hvac.AutomationConfig(), state, [_item(current)], surplus_w, bucket, at,
    ))


def test_a_shed_unit_waits_out_the_dwell_before_re_admission(writes, caplog) -> None:
    state = hvac._EngineState()
    t0 = 10_000.0

    _tick(state, writes, 2000.0, t0, "b0")
    assert state.boost_active[UID] is True

    # The unit's own draw tips the house into import: shed at once.
    shed_at = t0 + 60
    _tick(state, writes, -1500.0, shed_at, "b1")
    assert state.boost_active[UID] is False

    # Five minutes later the surplus is back over the entry threshold.
    caplog.set_level(logging.INFO)
    _tick(state, writes, 2000.0, shed_at + SETTLE_S + 1, "b2")
    assert state.boost_active[UID] is False, "re-admitted minutes after a shed"
    held = [r.getMessage() for r in caplog.records if "re-admission held" in r.getMessage()]
    assert len(held) == 1 and "'Upper'" in held[0]

    # Still inside the dwell on the next tick: held again, logged only once.
    _tick(state, writes, 2000.0, shed_at + SETTLE_S + 61, "b3")
    assert state.boost_active[UID] is False
    held = [r for r in caplog.records if "re-admission held" in r.getMessage()]
    assert len(held) == 1

    # Once the dwell has passed, the unit is admitted again.
    _tick(state, writes, 2000.0, shed_at + DWELL_S, "b4")
    assert state.boost_active[UID] is True
    assert [w["set_temperature"] for w in writes] == [22.0, 18.0, 22.0]

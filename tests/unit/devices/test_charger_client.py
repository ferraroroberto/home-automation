"""The charger client: found by MAC, unknown is never zero, and every write is read back."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.devices.car import charger_client
from src.devices.car.charger_client import (
    ChargerCommandError,
    ChargerConfigError,
    ChargerValueError,
    ChargeState,
    parse_reading,
)
from tests.unit.devices import _fake_charger
from tests.unit.devices._fake_charger import IDLE, FakeCharger


@pytest.fixture
def charger(monkeypatch: pytest.MonkeyPatch) -> FakeCharger:
    return _fake_charger.install(monkeypatch)


def _fetch() -> charger_client.ChargerStatus:
    return asyncio.run(charger_client.fetch_status())


def test_no_mac_means_not_set_up() -> None:
    assert _fetch() == charger_client.ChargerStatus(configured=False)


def test_a_value_that_is_not_a_mac_is_not_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("V2C_CHARGER_MAC", _fake_charger.HOST)
    assert _fetch().configured is False


def test_a_reading_carries_every_figure(charger: FakeCharger) -> None:
    charger.data.update(ChargeState=2, ChargePower=7200.0, ChargeEnergy=5.2, ChargeTime=4320,
                        IntensityMeasure_L1=31.2)
    reading = _fetch().reading
    assert reading is not None
    assert (reading.state, reading.power_w, reading.session_kwh) == (ChargeState.CHARGING, 7200.0, 5.2)
    assert (reading.charge_time_s, reading.current_l1_a, reading.current_l2_a) == (4320, 31.2, 0.0)
    assert (reading.house_w, reading.solar_w, reading.grid_w) == (1400.0, 2600.5, -1200.5)
    # The setting (6 A), not RealTimeData's Intensity, which is 0 with no car.
    assert (reading.set_current_a, reading.min_current_a, reading.max_current_a) == (6, 6, 32)
    assert (reading.dynamic, reading.paused, reading.locked) == (True, False, False)


def test_a_new_lease_is_found_again_by_mac_and_reading_goes_on(charger: FakeCharger) -> None:
    assert _fetch().reading is not None
    assert _fetch().reading is not None
    assert charger.lookups == 1  # the address is remembered between reads

    charger.host = "192.0.2.77"
    charger_client._next_lookup = 0.0
    assert _fetch().reading is not None
    assert charger.lookups == 2
    assert _fetch().reading is not None
    assert charger.lookups == 2


def test_one_failed_read_after_a_lookup_does_not_lose_the_address(charger: FakeCharger) -> None:
    charger.drop_next = 1
    assert _fetch().reading is None
    assert _fetch().reading is not None  # the next poll, well inside the lookup spacing
    assert charger.lookups == 1


def test_a_device_that_took_the_old_address_is_not_believed(
    charger: FakeCharger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _fetch().reading is not None
    old, charger.host = charger.host, "192.0.2.77"
    charger_client._next_lookup = 0.0

    async def get_text(host: str, path: str) -> str:
        return '{"other": "device"}' if host == old else await charger.get_text(host, path)

    monkeypatch.setattr(charger_client, "_get_text", get_text)
    assert _fetch().reading is not None


def test_an_unreachable_charger_has_no_reading_and_is_not_looked_up_every_time(charger: FakeCharger) -> None:
    assert _fetch().reading is not None
    charger.host = None
    charger_client._next_lookup = 0.0
    for _ in range(3):
        status = _fetch()
        assert status.configured is True and status.reading is None
    assert charger.lookups == 2


@pytest.mark.parametrize("missing", ["ChargePower", "ChargeEnergy", "HousePower"])
@pytest.mark.parametrize("value", [None, "", "nan"])
def test_a_field_the_unit_does_not_give_is_none(missing: str, value: object) -> None:
    field = {"ChargePower": "power_w", "ChargeEnergy": "session_kwh", "HousePower": "house_w"}[missing]
    assert getattr(parse_reading(json.dumps({**IDLE, missing: value}), "6", 1), field) is None


@pytest.mark.parametrize(("code", "state"), [
    (1, ChargeState.CONNECTED), (4, ChargeState.FAULT), (9, ChargeState.UNKNOWN), (None, ChargeState.UNKNOWN),
])
def test_charge_state_codes(code: object, state: ChargeState) -> None:
    assert parse_reading(json.dumps({**IDLE, "ChargeState": code}), "6", 1).state is state


def test_a_meter_clamp_fault_leaves_its_figures_out() -> None:
    reading = parse_reading(json.dumps({**IDLE, "SlaveError": 10}), "6", 1)
    assert (reading.house_w, reading.solar_w, reading.grid_w) == (None, None, None)
    assert reading.power_w == 0.0


@pytest.mark.parametrize("body", ["", "<html>", "[]", '{"a": 1}'])
def test_an_answer_that_is_not_the_charger_is_refused(body: str) -> None:
    with pytest.raises(ChargerCommandError):
        parse_reading(body, "6", 1)


@pytest.mark.usefixtures("device_writes_allowed")
class TestWrites:
    def test_each_control_is_sent_once_and_read_back(self, charger: FakeCharger) -> None:
        assert asyncio.run(charger_client.set_paused(True)).paused is True
        assert asyncio.run(charger_client.set_paused(False)).paused is False
        assert asyncio.run(charger_client.set_dynamic(False)).dynamic is False
        assert asyncio.run(charger_client.set_current(16)).set_current_a == 16
        assert charger.writes == ["Paused=1", "Paused=0", "Dynamic=0", "Intensity=16"]

    def test_a_command_the_unit_ignored_is_an_error(self, charger: FakeCharger) -> None:
        charger.ignore_writes = True
        with pytest.raises(ChargerCommandError, match="did not confirm"):
            asyncio.run(charger_client.set_paused(True))
        assert charger.writes == ["Paused=1"]

    def test_a_lost_answer_is_settled_by_the_read_back(self, charger: FakeCharger) -> None:
        charger.lose_answers = True
        assert asyncio.run(charger_client.set_dynamic(False)).dynamic is False
        assert charger.writes == ["Dynamic=0"]

    @pytest.mark.parametrize("amps", [5, 17, 33])
    def test_a_current_outside_the_units_limits_is_never_sent(self, charger: FakeCharger, amps: int) -> None:
        charger.data["MaxIntensity"] = 16
        with pytest.raises(ChargerValueError, match="between 6 and 16 A"):
            asyncio.run(charger_client.set_current(amps))
        assert charger.writes == []

    def test_an_unreachable_charger_is_sent_nothing(self, charger: FakeCharger) -> None:
        charger.host = None
        with pytest.raises(ChargerCommandError):
            asyncio.run(charger_client.set_paused(True))
        assert charger.writes == []

    def test_no_charger_set_up(self) -> None:
        with pytest.raises(ChargerConfigError):
            asyncio.run(charger_client.set_paused(True))

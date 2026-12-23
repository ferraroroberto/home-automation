"""A stand-in Trydan: answers the unit's three paths from memory, at one address at a time."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from src.devices.car import charger_client
from src.devices.car.charger_client import ChargerCommandError

#: A made-up address and hardware id; the documentation ranges reach nothing.
MAC = "02:00:00:00:00:01"
HOST = "192.0.2.10"

IDLE: Dict[str, Any] = {
    "ChargeState": 0, "ChargePower": 0.0, "ChargeEnergy": 0.0, "SlaveError": 0, "ChargeTime": 0,
    "GridPower": -1200.5, "HousePower": 1400.0, "FVPower": 2600.5, "Paused": 0, "Locked": 0,
    "Intensity": 0, "IntensityMeasure_L1": 0.0, "IntensityMeasure_L2": 0.0, "IntensityMeasure_L3": 0.0,
    "Dynamic": 1, "MinIntensity": 6, "MaxIntensity": 32,
}
CHARGER_BODY = json.dumps(IDLE)


class FakeCharger:
    """The unit at ``host``; every other address times out."""

    def __init__(self) -> None:
        self.host: Optional[str] = HOST
        self.data = dict(IDLE)
        self.set_current = 6
        self.writes: List[str] = []
        self.lookups = 0
        self.ignore_writes = False
        self.lose_answers = False
        self.drop_next = 0

    async def get_text(self, host: str, path: str) -> str:
        if self.drop_next:
            self.drop_next -= 1
            raise ChargerCommandError("the charger could not be reached")
        if host != self.host:
            raise ChargerCommandError("the charger did not answer in time")
        if path == "/RealTimeData":
            return json.dumps(self.data)
        verb, _, rest = path.lstrip("/").partition("/")
        if verb == "read":
            return str(self.set_current if rest == "Intensity" else self.data[rest])
        key, _, value = rest.partition("=")
        self.writes.append(rest)
        if not self.ignore_writes:
            if key == "Intensity":
                self.set_current = int(value)
            else:
                self.data[key] = int(value)
        if self.lose_answers:
            raise ChargerCommandError("the charger did not answer in time")
        return "OK"

    async def find(self, mac: str) -> Optional[str]:
        assert mac == MAC
        self.lookups += 1
        return self.host


def install(monkeypatch: Any) -> FakeCharger:
    """Put a fake charger behind the client, set up by MAC, with no wait between read-backs."""
    fake = FakeCharger()
    monkeypatch.setenv("V2C_CHARGER_MAC", MAC)
    monkeypatch.setattr(charger_client, "_get_text", fake.get_text)
    monkeypatch.setattr(charger_client, "resolve_ip_by_mac", fake.find)
    monkeypatch.setattr(charger_client, "_CONFIRM_WAIT_S", 0)
    return fake

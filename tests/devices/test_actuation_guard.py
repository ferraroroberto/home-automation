"""Every device write refuses before any network I/O under HOME_AUTOMATION_NO_ACTUATE=1.

The socket and subprocess layers are replaced by a recorder, so a write that
slipped past the guard shows up as a recorded call (or a refused connection)
instead of reaching a real device.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
import subprocess
from typing import Any, Awaitable, Callable, Iterator, Union

import pytest

import src.devices.actuation_guard as guard
from src.devices import elgato_client, hyperv_client
from src.devices.cameras import camera_client
from src.devices.car import charger_client
from src.devices.hvac import melcloud_client
from src.devices.tuya import tuya_client
from src.network import network_ap, network_router
from src.security import risco_client
from src.voice.ha_client import HaConfig, HomeAssistantClient


def _ha_client() -> HomeAssistantClient:
    return HomeAssistantClient(session=object(), config=HaConfig(base_url="http://ha.invalid", token="t"))  # type: ignore[arg-type]


_WRITES: dict[str, Callable[[], Union[Any, Awaitable[Any]]]] = {
    "tuya set_switch": lambda: tuya_client.set_switch("dev", True),
    "tuya set_brightness": lambda: tuya_client.set_brightness("dev", 50),
    "tuya set_cover": lambda: tuya_client.set_cover("dev", "open"),
    "melcloud set_device_state": lambda: melcloud_client.set_device_state("unit", power=True),
    "risco control_system": lambda: risco_client.control_system("disarm"),
    "risco set_zone_bypass": lambda: risco_client.set_zone_bypass(1, True),
    "elgato set_light_state": lambda: elgato_client.set_light_state("light", on=True),
    "charger set_paused": lambda: charger_client.set_paused(True),
    "charger set_dynamic": lambda: charger_client.set_dynamic(False),
    "charger set_current": lambda: charger_client.set_current(10),
    "camera ptz_start": lambda: camera_client.ptz_start("cam", pan=0.5),
    "camera ptz_stop": lambda: camera_client.ptz_stop("cam"),
    "camera ptz_step": lambda: camera_client.ptz_step("cam", pan=0.5),
    "camera ptz_absolute": lambda: camera_client.ptz_absolute("cam", pan=0.0, tilt=0.0),
    "camera set_preset": lambda: camera_client.set_preset("cam", "door"),
    "camera goto_preset": lambda: camera_client.goto_preset("cam", "1"),
    "camera remove_preset": lambda: camera_client.remove_preset("cam", "1"),
    "hyperv start_vm": hyperv_client.start_vm,
    "hyperv stop_vm": hyperv_client.stop_vm,
    "reboot access point": network_ap.reboot_access_point,
    "reboot router": network_router.reboot_router,
    "router client reboot": lambda: network_router.RouterClient("192.0.2.1", "u", "p").reboot(),
    "ha announce": lambda: _ha_client().announce("assist_satellite.x", "hi"),
    "ha call_service": lambda: _ha_client().call_service("cover", "open_cover", "cover.x"),
}


@pytest.fixture
def loop() -> Iterator[asyncio.AbstractEventLoop]:
    """An event loop built before the fake network layer, whose self-pipe needs real sockets."""
    event_loop = asyncio.new_event_loop()
    yield event_loop
    event_loop.close()


@pytest.fixture
def network_calls(loop: asyncio.AbstractEventLoop, monkeypatch) -> list[str]:
    """Replace sockets, DNS and subprocesses with a recorder that refuses every call."""
    calls: list[str] = []

    def record(name: str) -> Callable[..., Any]:
        def fake(*_args: Any, **_kwargs: Any) -> Any:
            calls.append(name)
            raise ConnectionRefusedError(f"fake network layer: {name}")

        return fake

    for attr in ("connect", "connect_ex", "send", "sendto", "sendall"):
        monkeypatch.setattr(socket.socket, attr, record(f"socket.{attr}"))
    monkeypatch.setattr(socket, "create_connection", record("socket.create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", record("socket.getaddrinfo"))
    for attr in ("run", "Popen", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, attr, record(f"subprocess.{attr}"))
    return calls


def _call(write: Callable[[], Union[Any, Awaitable[Any]]], loop: asyncio.AbstractEventLoop) -> None:
    result = write()
    if inspect.isawaitable(result):
        loop.run_until_complete(result)


def test_the_suite_runs_with_writes_blocked() -> None:
    assert guard.actuation_blocked()


@pytest.mark.parametrize("name", sorted(_WRITES))
def test_device_write_refuses_before_network(
    name: str, loop: asyncio.AbstractEventLoop, network_calls: list[str]
) -> None:
    with pytest.raises(guard.ActuationBlocked):
        _call(_WRITES[name], loop)
    assert network_calls == []


def test_guard_is_a_no_op_without_the_flag(monkeypatch) -> None:
    monkeypatch.delenv(guard.NO_ACTUATE_ENV, raising=False)
    assert not guard.actuation_blocked()
    guard.refuse_if_blocked("live write")

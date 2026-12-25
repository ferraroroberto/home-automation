"""Automatic Tuya rediscovery: the trigger, its cooldown and the reconcile.

The network map and the broadcast scan are faked; nothing leaves the machine
and nothing is written to a device.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from src.devices.tuya import tuya_client as T
from src.devices.tuya import tuya_rediscovery as R


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clear_backoff_state() -> None:
    T._backoff_state.clear()
    yield
    T._backoff_state.clear()


# ------------------------------------------------------------------ trigger
def test_one_failing_device_does_not_trigger() -> None:
    assert R.RediscoveryTrigger(_Clock()).due(1) is None


def test_several_failing_devices_trigger_once_per_cooldown() -> None:
    clock = _Clock()
    trigger = R.RediscoveryTrigger(clock)

    assert trigger.due(2) == R.DEVICES_FAILING
    clock.now += R.COOLDOWN_S - 1
    assert trigger.due(5) is None
    clock.now += 1
    assert trigger.due(5) == R.DEVICES_FAILING


def test_router_return_triggers_after_the_settle_delay() -> None:
    clock = _Clock()
    trigger = R.RediscoveryTrigger(clock)
    trigger.observe_router(True)
    trigger.observe_router(False)
    trigger.observe_router(False)
    assert trigger.due(5) is None  # router silent: the cooldown is not spent

    trigger.observe_router(True)
    assert trigger.due(0) is None  # devices are still rejoining
    clock.now += R._SETTLE_S
    assert trigger.due(0) == R.ROUTER_BACK
    assert trigger.due(0) is None


def test_router_return_waits_for_the_cooldown() -> None:
    clock = _Clock()
    trigger = R.RediscoveryTrigger(clock)
    trigger.observe_router(True)
    assert trigger.due(2) == R.DEVICES_FAILING
    for reachable in (False, False, True):
        trigger.observe_router(reachable)

    clock.now += R._SETTLE_S
    assert trigger.due(0) is None
    clock.now += R.COOLDOWN_S
    assert trigger.due(0) == R.ROUTER_BACK


@pytest.mark.parametrize("pings", [(True, False, True), (False, False, False, True)])
def test_a_lost_ping_or_a_router_never_seen_is_no_outage(pings: tuple) -> None:
    clock = _Clock()
    trigger = R.RediscoveryTrigger(clock)
    for reachable in pings:
        trigger.observe_router(reachable)
    clock.now += R._SETTLE_S
    assert trigger.due(0) is None


def test_a_router_that_stops_answering_ping_does_not_block_for_good() -> None:
    trigger = R.RediscoveryTrigger(_Clock())
    trigger.observe_router(True)
    for _ in range(R._MAX_HOLD_MISSES + 1):
        trigger.observe_router(False)
    assert trigger.due(2) == R.DEVICES_FAILING


# ---------------------------------------------------------------- reconcile
def _mac(n: int) -> str:
    return f"02:00:00:00:00:0{n}"


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Three devices with stored addresses, a fake network map and a fake scan."""

    class _Home:
        path = tmp_path / "devices.json"
        table: dict = {}
        beacons: dict = {}
        scans = 0
        scan_error: Exception | None = None

        def ips(self) -> list:
            return [row["ip"] for row in json.loads(self.path.read_text(encoding="utf-8"))]

        def run(self, reason: str = R.DEVICES_FAILING) -> R.Rediscovery:
            return asyncio.run(R.reconcile(reason))

    fake = _Home()
    fake.table, fake.beacons = {}, {}
    fake.path.write_text(
        json.dumps([
            {"id": f"dev-{n}", "mac": _mac(n), "ip": f"192.0.2.{n}", "key": "k", "version": "3.3"}
            for n in (1, 2, 3)
        ]),
        encoding="utf-8",
    )

    async def _resolve(macs):
        wanted = set(macs)
        return {mac: ip for mac, ip in fake.table.items() if mac in wanted}

    def _scan(_scan_time):
        fake.scans += 1
        if fake.scan_error:
            raise fake.scan_error
        return {i: {"ip": ip, "version": 3.3} for i, ip in fake.beacons.items()}

    monkeypatch.setattr(T, "_DEVICE_FILE", fake.path)
    monkeypatch.setattr(T, "_scan_lan", _scan)
    monkeypatch.setattr(R, "resolve_ips_by_mac", _resolve)
    return fake


def _fail(*device_ids: str) -> None:
    for device_id in device_ids:
        T._record_backoff_failure(device_id)


def test_the_network_map_alone_reconciles_every_failing_device(home) -> None:
    _fail("dev-1", "dev-2")
    home.table = {_mac(1): "192.0.2.11", _mac(2): "192.0.2.12", _mac(3): "192.0.2.3"}

    result = home.run()

    assert home.ips() == ["192.0.2.11", "192.0.2.12", "192.0.2.3"]
    assert home.scans == 0
    assert result.confirmed and result.updated == ("dev-1", "dev-2")
    assert T.failing_device_ids() == set()  # polled again at once


def test_the_scan_covers_what_the_map_does_not_know(home) -> None:
    _fail("dev-1", "dev-2")
    home.table = {_mac(1): "192.0.2.11"}
    home.beacons = {"dev-1": "192.0.2.11", "dev-2": "192.0.2.12"}

    result = home.run()

    assert home.ips() == ["192.0.2.11", "192.0.2.12", "192.0.2.3"]
    assert home.scans == 1
    assert result.confirmed and result.updated == ("dev-1", "dev-2")


def test_the_map_never_moves_a_device_that_is_not_failing(home) -> None:
    """A stale lease row only earns a scan, which has the last word."""
    _fail("dev-1", "dev-2")
    home.table = {_mac(1): "192.0.2.11", _mac(2): "192.0.2.12", _mac(3): "192.0.2.99"}
    home.beacons = {"dev-3": "192.0.2.3"}

    home.run()

    assert home.ips() == ["192.0.2.11", "192.0.2.12", "192.0.2.3"]
    assert home.scans == 1


def test_a_router_return_scans_with_nothing_failing_yet(home) -> None:
    home.beacons = {"dev-3": "192.0.2.13"}

    result = home.run(R.ROUTER_BACK)

    assert home.ips()[2] == "192.0.2.13"
    assert result.confirmed


@pytest.mark.parametrize("error", [None, OSError("port in use")])
def test_a_scan_that_finds_nothing_or_fails_is_not_confirmed(
    home, error: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    _fail("dev-1", "dev-2")
    home.scan_error = error

    with caplog.at_level(logging.INFO, logger="tuya"):
        result = home.run()

    assert not result.confirmed
    assert result.unlocated == ("dev-1", "dev-2")
    assert "not confirmed" in caplog.text
    assert "✅ Tuya rediscovery" not in caplog.text
    assert T.failing_device_ids() == {"dev-1", "dev-2"}


def test_a_failing_device_with_no_stored_address_is_scanned_for(home) -> None:
    """A command to an address-less device counts as failing: never a silent success."""
    _fail("dev-9", "dev-8")

    result = home.run()

    assert home.scans == 1
    assert not result.confirmed and result.unlocated == ("dev-8", "dev-9")


# ----------------------------------------------------------------- the task
def test_a_tick_pings_reconciles_and_drops_the_card_snapshot(
    home, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.webapp import tuya_address_monitor as M

    _fail("dev-1", "dev-2")
    home.table = {_mac(1): "192.0.2.11", _mac(2): "192.0.2.12"}
    dropped: list = []
    monkeypatch.setattr(M, "_ping_reachable", lambda *_a: True)
    monkeypatch.setattr(M.TUYA_SNAPSHOT, "invalidate", lambda: dropped.append(True))
    trigger = R.RediscoveryTrigger(_Clock())

    asyncio.run(M._tick(trigger, "192.0.2.254"))
    _fail("dev-1", "dev-2")
    asyncio.run(M._tick(trigger, "192.0.2.254"))  # inside the cooldown

    assert home.ips()[:2] == ["192.0.2.11", "192.0.2.12"]
    assert dropped == [True]

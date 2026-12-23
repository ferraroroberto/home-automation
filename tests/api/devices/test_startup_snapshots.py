"""The Devices and Security first reads answer from memory.

The owner fills these snapshots at boot and the telemetry sampler keeps lights and
circuits filled; plugs and cameras answer an old reading at once, with its age,
while one refresh runs behind. A device never read is an error, not an empty list.

Every upstream is faked.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from app.webapp import telemetry_sampler
from app.webapp.routers.energy import circuits
from app.webapp.routers.home import lights, tuya
from app.webapp.routers.security import cameras
from src.devices.cameras.camera_client import CameraInfo
from src.energy.meters.athom_client import CircuitsState


def _age(snap: Any, seconds: float) -> None:
    """Make the held value and the last refresh attempt *seconds* older."""
    snap._built -= seconds
    snap._attempted -= seconds


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Fake plug and camera reads that can be parked or made to fail."""
    ctl: Dict[str, Any] = {"calls": 0, "release": None, "fail": False}

    async def read() -> None:
        ctl["calls"] += 1
        if ctl["fail"]:
            raise OSError("nothing answers")
        if ctl["release"] is not None:
            await asyncio.wait_for(ctl["release"].wait(), 10)

    async def fake_plugs() -> List[Dict[str, Any]]:
        await read()
        return [{"device_id": "plug-1", "reachable": True, "power_w": float(ctl["calls"])}]

    async def fake_cameras() -> List[CameraInfo]:
        await read()
        return [CameraInfo(id="cam-1", host="192.0.2.20", reachable=True)]

    monkeypatch.setattr(tuya.TUYA_SNAPSHOT, "_fetch", fake_plugs)
    monkeypatch.setattr(cameras, "fetch_cameras", fake_cameras)
    monkeypatch.setattr(cameras, "load_camera_display_names", lambda: {})
    monkeypatch.setattr(tuya, "load_tuya_display_names", lambda: {})
    monkeypatch.setattr(tuya, "load_hidden_tuya_ids", lambda: set())
    return ctl


ROUTES = [
    (tuya.list_tuya, tuya.TUYA_SNAPSHOT, "devices"),
    (cameras.list_cameras, cameras.CAMERAS_SNAPSHOT, "cameras"),
]


@pytest.mark.parametrize("route, snapshot, key", ROUTES, ids=["plugs", "cameras"])
def test_an_old_reading_is_answered_at_once_with_its_age(
    upstream: Dict[str, Any], route: Any, snapshot: Any, key: str
) -> None:
    async def run() -> None:
        await snapshot.warm()
        upstream["release"] = asyncio.Event()
        _age(snapshot, 120)
        body = await asyncio.wait_for(route(), timeout=1.0)
        assert len(body[key]) == 1
        assert body["snapshot"]["stale"] is True
        assert body["snapshot"]["age_seconds"] >= 120
        upstream["release"].set()
        await asyncio.sleep(0.05)
        assert (await route())["snapshot"]["stale"] is False

    asyncio.run(run())
    assert upstream["calls"] == 2  # the warm-up and one refresh behind


@pytest.mark.parametrize("route, snapshot, key", ROUTES, ids=["plugs", "cameras"])
def test_a_never_read_device_is_an_error_not_an_empty_list(
    upstream: Dict[str, Any], route: Any, snapshot: Any, key: str
) -> None:
    upstream["fail"] = True

    async def run() -> None:
        await snapshot.warm()  # a failed warm-up installs nothing
        with pytest.raises(HTTPException) as raised:
            await route()
        assert raised.value.status_code >= 500

    asyncio.run(run())


def test_the_sampler_fills_the_lights_and_circuits_the_page_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: List[str] = []

    async def fake_lights() -> List[Any]:
        calls.append("lights")
        return []

    async def fake_circuits() -> CircuitsState:
        calls.append("circuits")
        return CircuitsState(meters=[], discovery_ok=True, error=None)

    for target, fake in (
        ("src.devices.elgato_client.fetch_lights", fake_lights),
        ("src.energy.meters.athom_client.fetch_circuits_state", fake_circuits),
        ("app.webapp.routers.home.lights.fetch_lights", fake_lights),
        ("app.webapp.routers.energy.circuits.fetch_circuits_state", fake_circuits),
    ):
        monkeypatch.setattr(target, fake)

    async def run() -> None:
        await telemetry_sampler._collect_lights()
        await telemetry_sampler._collect_circuits()
        await lights.list_lights()
        await circuits.get_circuits()

    asyncio.run(run())
    assert calls == ["lights", "circuits"]  # the page reads cost no second sweep


def test_a_reader_waiting_on_a_slow_warm_up_does_not_fetch_again(
    upstream: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warm-up longer than the freshness bound must not be paid twice."""
    monkeypatch.setattr(cameras.CAMERAS_SNAPSHOT, "max_age_s", 0.01)

    async def run() -> None:
        upstream["release"] = asyncio.Event()
        warm = asyncio.create_task(cameras.CAMERAS_SNAPSHOT.warm())
        await asyncio.sleep(0)
        reader = asyncio.create_task(cameras.list_cameras())
        await asyncio.sleep(0.05)  # the warm-up is now older than max_age_s
        upstream["release"].set()
        await warm
        assert len((await reader)["cameras"]) == 1
        assert upstream["calls"] == 1

    asyncio.run(run())

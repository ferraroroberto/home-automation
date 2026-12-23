"""One RISCO event-log fetch serves the page and both alarm engines (#1470),
and no engine ever acts on a log older than its own scan clock."""

from __future__ import annotations

import asyncio
import time
from typing import List

import pytest

from app.webapp import _event_log_scan as scan_mod
from app.webapp import alarm_scene_automation as scene
from app.webapp import security_override_automation as override
from app.webapp._event_log_scan import EVENTS_SNAPSHOT, EventLogScanner
from src.security.risco_client import SecurityEvent, SecurityState

_INTERVAL_S = 20
_INTRUSION = SecurityState(reachable=True, label="x", mode="armed", ongoing_alarm=True)


class _Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(time, "monotonic", c)
    return c


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> List[float]:
    """Both engines over one fake cloud log; yields the instant of each fetch."""
    fetched: List[float] = []

    async def fake_fetch(count: int = 50) -> List[SecurityEvent]:
        fetched.append(clock.now)
        await asyncio.sleep(0)
        return []

    monkeypatch.setattr(scene, "fetch_events", fake_fetch)
    monkeypatch.setattr(override, "fetch_events", fake_fetch)
    monkeypatch.setattr(scan_mod, "fetch_events", fake_fetch)
    monkeypatch.setattr(scene, "load_alarm_scene_config", lambda: scene.AlarmSceneConfig(event_scan_interval_s=_INTERVAL_S))
    monkeypatch.setattr(
        override, "load_override_automation_config",
        lambda: override.OverrideAutomationConfig(event_scan_interval_s=_INTERVAL_S),
    )
    # One enabled rule, so the override engine does not skip its scan.
    rule = type("Rule", (), {"zone_id": 1, "enabled": True, "max_retries": 2})()
    monkeypatch.setattr(override, "load_overrides", lambda: [rule])
    monkeypatch.setattr(override, "load_override_session", lambda: type("S", (), {"auto_bypassed_zones": []})())
    for engine in (scene, override):
        monkeypatch.setattr(engine._scanner, "last_scan", None)
        monkeypatch.setattr(engine._scanner, "running", False)
    return fetched


async def _presence_tick(*, intrusion: bool = True) -> None:
    """The presence loop's two calls, then let the detached scans finish."""
    joined = scene.consider_security_read(_INTRUSION) if intrusion else False
    override.consider_security_read(join_scan=joined)
    for _ in range(10):
        await asyncio.sleep(0)


def test_both_engines_scan_one_fetch_per_interval(log: List[float], clock: _Clock) -> None:
    async def run() -> None:
        for _ in range(7):  # 0..60 s at the presence loop's 10 s poll
            await _presence_tick()
            clock.now += 10

    asyncio.run(run())
    assert log == [5000.0, 5020.0, 5040.0, 5060.0]


def test_an_alarm_starting_between_scans_brings_the_engines_into_step(
    log: List[float], clock: _Clock
) -> None:
    async def run() -> None:
        await _presence_tick(intrusion=False)  # the override engine alone
        for _ in range(5):
            clock.now += 10
            await _presence_tick()

    asyncio.run(run())
    assert log == [5000.0, 5010.0, 5030.0, 5050.0]


def test_an_engine_never_acts_on_a_log_older_than_its_scan(clock: _Clock) -> None:
    """Whatever the page left in memory, the log a scan acts on began no earlier
    than the scan came due, so it is never older than the 20 s limit."""
    built: List[float] = []

    async def fetch() -> List[SecurityEvent]:
        built.append(clock.now)
        return [SecurityEvent(time=f"{clock.now:.0f}", type="triggered", zone_id=1)]

    acted: List[tuple[float, float]] = []

    async def handle(event: SecurityEvent) -> None:
        acted.append((clock.now, float(event.time)))

    scanner = EventLogScanner(logger=scan_mod.logging.getLogger("t"), read_fail_msg="%s", claim_before_handle=True)

    async def run() -> None:
        for step in range(40):
            clock.now += 7
            if step % 2:  # a page read keeps renewing the shared log
                await EVENTS_SNAPSHOT.refresh(fetch)
                clock.now += 1
            if scanner.due(_INTERVAL_S):
                await scanner.scan(
                    fetch=fetch, wanted=lambda e: True, load_cursor=lambda: "0",
                    save_cursor=lambda _t: None, handle=handle,
                )

    asyncio.run(run())
    assert len(acted) > 5
    assert all(now - read_at <= _INTERVAL_S for now, read_at in acted)
    assert all(now == read_at for now, read_at in acted)  # no page read was reused


def test_a_failed_shared_fetch_is_retried_by_the_other_engine(
    log: List[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: List[int] = []

    async def failing(count: int = 50) -> List[SecurityEvent]:
        tries.append(1)
        raise RuntimeError("cloud down")

    monkeypatch.setattr(scene, "fetch_events", failing)
    asyncio.run(_presence_tick())
    assert len(tries) == 1 and len(log) == 1


def test_a_hung_fetch_gives_way(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scan_mod, "FETCH_TIMEOUT_S", 0.01)

    async def hung(count: int = 50) -> List[SecurityEvent]:
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(scan_mod, "fetch_events", hung)

    async def run() -> List[SecurityEvent]:
        with pytest.raises(scan_mod.RiscoCommandError, match="within"):
            await EVENTS_SNAPSHOT.read()

        async def ok() -> List[SecurityEvent]:
            return []

        return await EVENTS_SNAPSHOT.read_since(time.monotonic(), ok)

    assert asyncio.run(run()) == []

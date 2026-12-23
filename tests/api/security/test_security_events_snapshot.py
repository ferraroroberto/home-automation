"""``/api/security/events`` from the event log the alarm engines share (#1470)."""

from __future__ import annotations

from typing import List

import pytest
from fastapi.testclient import TestClient

from src.security.risco_client import SecurityEvent, SecurityState


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> List[int]:
    counts: List[int] = []

    async def fake_fetch(count: int = 50) -> List[SecurityEvent]:
        counts.append(count)
        return [SecurityEvent(time=f"2026-01-01T00:00:{59 - i:02d}Z", name=f"e{i}") for i in range(min(count, 60))]

    monkeypatch.setattr("app.webapp._event_log_scan.fetch_events", fake_fetch)
    monkeypatch.setattr("app.webapp.routers.security.security.fetch_events", fake_fetch)
    return counts


def test_repeat_reads_share_one_login_and_keep_their_count(client: TestClient, fetches: List[int]) -> None:
    full = client.get("/api/security/events?count=50").json()
    short = client.get("/api/security/events?count=3").json()
    assert fetches == [50]
    assert len(full["events"]) == 50
    assert short["events"] == full["events"][:3]
    assert short["snapshot"]["age_seconds"] >= 0


def test_a_deeper_read_than_the_shared_log_goes_to_the_cloud(client: TestClient, fetches: List[int]) -> None:
    client.get("/api/security/events?count=50")
    assert len(client.get("/api/security/events?count=60").json()["events"]) == 60
    assert fetches == [50, 60]


@pytest.mark.parametrize("fails", [False, True])
def test_an_arm_or_bypass_refetches_the_log(
    client: TestClient, fetches: List[int], monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    async def fake_write(*_a, **_k) -> SecurityState:
        if fails:
            raise RuntimeError("no confirmation")
        return SecurityState(reachable=True, label="Disarmed", mode="disarmed")

    monkeypatch.setattr("app.webapp.routers.security.security.perform_manual_alarm_action", fake_write)
    monkeypatch.setattr("app.webapp.routers.security.security.set_zone_bypass", fake_write)
    client.get("/api/security/events")
    client.post("/api/security/disarm")
    client.get("/api/security/events")
    client.post("/api/security/zones/1/bypass", json={"bypass": True})
    client.get("/api/security/events")
    assert fetches == [50, 50, 50]

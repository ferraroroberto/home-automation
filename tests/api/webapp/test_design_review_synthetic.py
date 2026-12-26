"""The design-review synthetic webapp serves fixed readings, never the host's.

The walk compares a screen's control inventory across two runs at one commit;
a runtime label read live from the host's battery (``1 h 05 min`` in one run,
``59 min`` in the next) changes it on an unchanged tree.
"""

from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

from app.webapp.routers.home import pc_fleet
from app.webapp.routers.home import searxng as searxng_router
from scripts import design_review_synthetic
from src.energy.meters import ups_client
from src.voice import searxng_client


def _keep_process_unpinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo, after the test, what ``_serve`` rebinds or writes beyond the UPS read."""
    for owner, name in (
        (searxng_client, "fetch_searxng_state"),
        (searxng_router, "fetch_searxng_state"),
        (pc_fleet, "_hub_get"),
    ):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    monkeypatch.setattr("tests.e2e._isolation.seed_databases", lambda: None, raising=False)
    monkeypatch.setattr(design_review_synthetic, "_settle_unconfigured_reads", lambda: None, raising=False)


def test_serve_pins_the_searxng_and_pc_fleet_reads(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither Docker nor the fleet hub of the machine running it is read once ``_serve`` has run."""
    monkeypatch.setattr("app.webapp.serve.run", lambda *a, **k: None)
    monkeypatch.setattr(ups_client, "fetch_ups_state", ups_client.fetch_ups_state)
    monkeypatch.setattr("app.webapp.routers.energy.ups.fetch_ups_state", ups_client.fetch_ups_state)
    _keep_process_unpinned(monkeypatch)

    design_review_synthetic._serve(0, None)

    assert client.get("/api/searxng").json()["searxng"]["phase"] == "serving"
    machines = client.get("/api/pc-fleet/machines").json()["machines"]
    assert [m["id"] for m in machines] == ["synthetic-desktop", "synthetic-laptop"]


def test_serve_pins_the_ups_reading_and_the_route_reports_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live host reading never reaches ``/api/ups`` once ``_serve`` has run."""
    live_state = ups_client.UpsState(
        available=True, source="windows_battery", status="online",
        mains_online=True, runtime_seconds=1980,
    )

    def live() -> ups_client.UpsState:
        return live_state

    monkeypatch.setattr(ups_client, "fetch_ups_state", live)
    monkeypatch.setattr("app.webapp.routers.energy.ups.fetch_ups_state", live)
    # Registers every other binding for restore: pinning rebinds them in place.
    for name, module in list(sys.modules.items()):
        if getattr(module, "fetch_ups_state", None) is live:
            monkeypatch.setattr(module, "fetch_ups_state", live)
    monkeypatch.setattr("app.webapp.serve.run", lambda *a, **k: None)
    _keep_process_unpinned(monkeypatch)

    design_review_synthetic._serve(0, None)

    runtimes = {client.get("/api/ups").json()["ups"]["runtime_seconds"] for _ in range(2)}
    assert runtimes == {3600}

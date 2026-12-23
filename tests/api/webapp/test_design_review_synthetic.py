"""The design-review synthetic webapp serves one fixed UPS reading.

The walk compares a screen's control inventory across two runs at one commit;
a runtime label read live from the host's battery (``1 h 05 min`` in one run,
``59 min`` in the next) changes it on an unchanged tree.
"""

from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

from scripts import design_review_synthetic
from src.energy.meters import ups_client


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

    design_review_synthetic._serve(0, None)

    runtimes = {client.get("/api/ups").json()["ups"]["runtime_seconds"] for _ in range(2)}
    assert runtimes == {3600}

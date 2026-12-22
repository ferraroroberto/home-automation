"""Charger fixtures: a sample ``/api/charger`` body and a stub that applies controls to it."""

from __future__ import annotations

import time
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route

from tests.e2e.fixtures._routes import json_body


@pytest.fixture
def sample_charger() -> Dict:
    """A charger mid-session on one phase, its own meter exporting."""
    return {
        "configured": True,
        "reading": {
            "ts": int(time.time()), "state": "charging", "charging": True, "plugged_in": True, "fault": False,
            "power_w": 3680.0, "session_kwh": 5.24,
            "charge_time_s": 5130, "current_l1_a": 16.02, "current_l2_a": 0.0, "current_l3_a": 0.0,
            "paused": False, "locked": False, "dynamic": True, "set_current_a": 16,
            "min_current_a": 6, "max_current_a": 32,
            "house_w": 1439.8, "solar_w": 6414.6, "grid_w": -1294.9,
        },
        "snapshot": {"built_at": "", "age_seconds": 0.0},
    }


@pytest.fixture
def mock_charger(page: Page) -> Callable[[Dict], List[Dict]]:
    """Stub the charger on ``page``; returns the list of controls it was sent."""
    fields = {"paused": "paused", "dynamic": "dynamic", "current_a": "set_current_a"}

    def _install(body: Dict) -> List[Dict]:
        sent: List[Dict] = []

        def _control(route: Route) -> None:
            patch = route.request.post_data_json
            sent.append(patch)
            for name, value in patch.items():
                body["reading"][fields[name]] = value
            route.fulfill(status=200, content_type="application/json", body=json_body(body))

        page.route("**/api/charger", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json_body(body),
        ))
        page.route("**/api/charger/control", _control)
        return sent
    return _install

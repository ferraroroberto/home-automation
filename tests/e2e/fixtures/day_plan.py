"""A synthetic AC day plan for the browser suite and the screenshot baseline.

The units are the `sample_units` fixtures (unit-1..3), whose names the page
takes from the AC tab; every figure here is made up, never a real reading.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from datetime import date
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route

from src.devices.hvac import hvac_day_plan as day_plan
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.hvac_automation import BoostCoordinatorConfig

PRESETS = [{"id": "p1", "name": "Winter v1"}, {"id": "p2", "name": "Winter v2"}]
UNIT_IDS = ("unit-1", "unit-2", "unit-3")


def _on(entry_id: str, time: str, set_c: Optional[float] = None) -> Dict[str, Any]:
    return {"id": entry_id, "time": time, "operation_mode": "Heat", "set_temperature": set_c}


def _off(entry_id: str, time: str) -> Dict[str, Any]:
    return {"id": entry_id, "time": time, "power": False}


def _rule(heat: float) -> Dict[str, Any]:
    return {"enabled": True, "heat_target": heat, "boost_enabled": True, "boost_offset_c": 2.0}


_COORDINATOR = asdict(BoostCoordinatorConfig())

# Each preset in the export form; the page's plans come from these through the
# real day-plan computation, so a draft edited in the page plans the same way.
_SETTINGS: Dict[str, Dict[str, Any]] = {
    "p1": {
        "rules": {"unit-1": _rule(21.0)},
        "schedules": {
            "unit-1": [_on("u1-on", "07:00"), _off("u1-off", "23:00")],
            "unit-2": [_off("u2-off", "08:00"), _on("u2-on", "17:00", 21.0), _on("u2-night", "23:00", 20.0)],
        },
        "boost_coordinator": _COORDINATOR,
    },
    "p2": {
        "rules": {"unit-1": _rule(20.5)},
        "schedules": {
            "unit-1": [_on("u1-on", "06:30"), _off("u1-off", "22:00")],
            "unit-2": [_off("u2-off", "07:30"), _on("u2-on", "18:00", 20.5), _on("u2-night", "23:00", 19.5)],
            "unit-3": [_on("u3-on", "10:00", 19.0), _off("u3-off", "16:00")],
        },
        "boost_coordinator": _COORDINATOR,
    },
}


def plan_of(settings: Dict[str, Any], day: str) -> Dict[str, Any]:
    """The real day-plan computation over an export-form ``settings``: units and points."""
    return day_plan.plan_for_day(presets.parse_settings(settings), date.fromisoformat(day), UNIT_IDS)


def _wave(base: float, swing: float, peak_hour: int) -> List[float]:
    return [round(base + swing * math.cos((h - peak_hour) / 24 * 2 * math.pi), 1) for h in range(24)]


def day_plan_body(date: str, preset: Optional[str], compare: Optional[str],
                  known: Optional[List[Dict[str, Any]]] = None,
                  settings: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    known = known or PRESETS
    settings = settings or _SETTINGS
    main = preset or "p2"  # the loaded one, as the server defaults
    chosen = [main] + ([compare] if compare and compare != main else [])
    names = {p["id"]: p["name"] for p in known}
    return {
        "date": date,
        "weekend": False,
        "loaded_id": "p2",
        "presets": known,
        "outdoor": {"available": True, "hourly": _wave(9.0, 4.0, 15), "mean_c": 9.0, "forecast": True},
        "expected": {
            "source": "recorded", "date": "2026-01-08", "outdoor_mean_c": 9.3,
            "rooms": {"unit-1": _wave(20.0, 1.2, 16), "unit-2": _wave(19.5, 1.0, 20),
                      "unit-3": _wave(17.5, 0.6, 15)},
        },
        "plans": [{"id": pid, "name": names[pid], **plan_of(settings[pid], date)} for pid in chosen],
        "units": [{"unit_id": uid, "name": None} for uid in UNIT_IDS],
    }


class DayPlanCalls(List[str]):
    """The day-plan URLs asked, in order; ``saved`` holds each preset POSTed."""

    def __init__(self) -> None:
        super().__init__()
        self.saved: List[Dict[str, Any]] = []
        self.writes: List[str] = []


@pytest.fixture
def mock_day_plan(page: Page) -> Callable[[], DayPlanCalls]:
    """Answer the day plan, its draft planning, and the presets it reads and saves.

    The draft is planned by the real computation; a saved draft becomes a new
    preset the day plan can then show. Any other write is recorded in
    ``writes``, so a test can assert that nothing else was sent.
    """

    def _install() -> DayPlanCalls:
        calls = DayPlanCalls()
        known = [dict(p) for p in PRESETS]
        settings = {pid: json.loads(json.dumps(body)) for pid, body in _SETTINGS.items()}

        def reply(route: Route, body: Any, status: int = 200) -> None:
            route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

        def handle_plan(route: Route) -> None:
            req = route.request
            if req.method == "POST" and urlparse(req.url).path.endswith("/draft"):
                draft = req.post_data_json
                reply(route, {"date": draft["date"], **plan_of(draft["settings"], draft["date"])})
                return
            calls.append(req.url)
            query = {k: v[0] for k, v in parse_qs(urlparse(req.url).query).items()}
            reply(route, day_plan_body(query.get("date", "2026-01-15"), query.get("preset"),
                                       query.get("compare"), known, settings))

        def listing() -> Dict[str, Any]:
            return {"presets": [{**p, "saved_at": 1767700000, "automatic": False, "units": 3, "schedules": 6}
                                for p in known], "loaded_id": "p2", "edited": False}

        def handle_presets(route: Route) -> None:
            req = route.request
            path = urlparse(req.url).path.split("/api/hvac/presets", 1)[1].strip("/")
            if req.method == "GET" and path in settings:
                reply(route, {"label": path, "saved_at": 1767700000, **settings[path]})
            elif req.method == "GET" and not path:
                reply(route, listing())
            elif req.method == "POST" and not path:
                body = req.post_data_json
                presets.parse_settings(body["settings"])  # what the server would refuse
                new_id = f"p{len(known) + 1}"
                known.append({"id": new_id, "name": body["name"]})
                settings[new_id] = body["settings"]
                calls.saved.append(body)
                reply(route, listing())
            else:
                calls.writes.append(f"{req.method} {req.url}")
                reply(route, {"detail": "not in this fixture"}, 404)

        page.route("**/api/hvac/day-plan**", handle_plan)
        page.route("**/api/hvac/presets", handle_presets)
        page.route("**/api/hvac/presets/**", handle_presets)
        return calls

    return _install

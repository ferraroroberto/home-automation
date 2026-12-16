"""A synthetic AC day plan for the browser suite and the screenshot baseline.

The units are the `sample_units` fixtures (unit-1..3), whose names the page
takes from the AC tab; every figure here is made up, never a real reading.
"""

from __future__ import annotations

import json
import math
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Route

PRESETS = [{"id": "p1", "name": "Winter v1"}, {"id": "p2", "name": "Winter v2"}]


def _seg(start: int, end: int, power: Optional[bool], aim: Optional[float] = None,
         boost: Optional[float] = None, mode: Optional[str] = "Heat") -> Dict[str, Any]:
    return {
        "start": start, "end": end, "power": power, "mode": mode if power else None,
        "aim_c": aim, "aim_source": "rule" if aim is not None else None, "boost_c": boost,
    }


_PLANS = {
    "p1": {
        "unit-1": [_seg(0, 420, False), _seg(420, 1380, True, 21.0, 23.0), _seg(1380, 1440, False)],
        "unit-2": [_seg(0, 480, True, 20.0), _seg(480, 1020, False), _seg(1020, 1380, True, 21.0),
                   _seg(1380, 1440, True, 20.0)],
        "unit-3": [_seg(0, 1440, None, mode=None)],
    },
    "p2": {
        "unit-1": [_seg(0, 390, False), _seg(390, 1320, True, 20.5, 22.5), _seg(1320, 1440, False)],
        "unit-2": [_seg(0, 450, True, 19.5), _seg(450, 1080, False), _seg(1080, 1380, True, 20.5),
                   _seg(1380, 1440, True, 19.5)],
        "unit-3": [_seg(0, 600, False), _seg(600, 960, True, 19.0), _seg(960, 1440, False)],
    },
}


def _wave(base: float, swing: float, peak_hour: int) -> List[float]:
    return [round(base + swing * math.cos((h - peak_hour) / 24 * 2 * math.pi), 1) for h in range(24)]


def day_plan_body(date: str, preset: Optional[str], compare: Optional[str]) -> Dict[str, Any]:
    main = preset or "p2"  # the loaded one, as the server defaults
    chosen = [main] + ([compare] if compare and compare != main else [])
    names = {p["id"]: p["name"] for p in PRESETS}
    return {
        "date": date,
        "weekend": False,
        "loaded_id": "p2",
        "presets": PRESETS,
        "outdoor": {"available": True, "hourly": _wave(9.0, 4.0, 15), "mean_c": 9.0, "forecast": True},
        "expected": {
            "source": "recorded", "date": "2026-01-08", "outdoor_mean_c": 9.3,
            "rooms": {"unit-1": _wave(20.0, 1.2, 16), "unit-2": _wave(19.5, 1.0, 20),
                      "unit-3": _wave(17.5, 0.6, 15)},
        },
        "plans": [{"id": pid, "name": names[pid], "units": _PLANS[pid]} for pid in chosen],
        "units": [{"unit_id": uid, "name": None} for uid in ("unit-1", "unit-2", "unit-3")],
    }


@pytest.fixture
def mock_day_plan(page: Page) -> Callable[[], List[str]]:
    """Answer /api/hvac/day-plan from the query; returns the list of URLs asked."""

    def _install() -> List[str]:
        asked: List[str] = []

        def handle(route: Route) -> None:
            asked.append(route.request.url)
            query = {k: v[0] for k, v in parse_qs(urlparse(route.request.url).query).items()}
            body = day_plan_body(query.get("date", "2026-01-15"), query.get("preset"), query.get("compare"))
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/hvac/day-plan**", handle)
        return asked

    return _install

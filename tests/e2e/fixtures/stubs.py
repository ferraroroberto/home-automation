"""Autouse stubs that keep every browser test off the household's live services."""

from __future__ import annotations

import json
from typing import Iterator, List
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import BrowserContext, Page, Route

from tests.e2e.fixtures.ev_savings import ev_savings_settings_body
from tests.e2e.fixtures.tesla import tesla_settings_body

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# The vendored usage log posts views and taps from every page, so it is
# answered here rather than counted: no test is about it, and none should
# have to stub it.
_USAGE_PATH = "/api/usage/events"


def refuse_unstubbed_writes(context: BrowserContext, refused: List[str]) -> None:
    """Answer every write no page stub claimed, so it never reaches the server.

    The disposable instance has no configuration of the household's, but a write
    that reaches it could still move a device found without any, and the live
    tray adopted with ``E2E_LIVE=1`` has all of it.
    A context route sits under every page route: it sees only what no stub
    answered, including what one passed on with ``route.fallback()``. Each
    refused write is recorded in ``refused`` as ``"METHOD /path"``.
    """

    def handle(route: Route) -> None:
        request = route.request
        if request.method in _READ_METHODS:
            route.fallback()
            return
        path = urlsplit(request.url).path
        if path == _USAGE_PATH:
            route.fulfill(status=204)
            return
        refused.append(f"{request.method} {path}")
        route.fulfill(status=503, content_type="application/json",
                      body='{"detail":"write not stubbed"}')

    context.route("**/api/**", handle)


def stub_home_assistant_api(page: Page) -> None:
    """Never let a browser regression test inspect the household's live HA."""

    page.route(
        "**/api/ha",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"satellites":[],"interactions":[],"voice_transcriber":true}',
        ),
    )


def stub_circuits_api(page: Page) -> None:
    """Never let a browser regression test run a live mDNS sweep (issue #25).

    Unstubbed, ``GET /api/circuits`` really browses the LAN, so the suite's
    results would depend on whether a CT-clamp meter happens to be powered on —
    and every discovered channel adds a ``.device-row`` to the IoT tab, which
    silently broke the plug row counts. Same reasoning as the HA stub above.
    Tests that want meters install their own route over this one.
    """

    page.route(
        "**/api/circuits",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"meters":[],"discovery_ok":true,"error":null}',
        ),
    )


def stub_network_api(page: Page) -> None:
    """Never let a browser regression test read the live router and AP (#884).

    The Devices tab reads ``GET /api/network`` on entry since #884 (its
    Network group's rows), and the real read logs in to the router and polls
    the access point. An empty snapshot keeps every Devices test off the LAN;
    tests that want a network install ``mock_network`` over this one.
    """

    def handle(route: Route) -> None:
        if route.request.method != "GET":
            route.fulfill(status=503, content_type="application/json",
                          body='{"detail":"network not stubbed"}')
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"internet":null,"access_point":null,"router":null,"wifi":null,"devices":[]}',
        )

    page.route("**/api/network", handle)
    page.route("**/api/network?*", handle)


def stub_tesla_api(page: Page) -> None:
    """Keep the car card hidden unless a test installs ``mock_tesla``.

    ``GET /api/tesla`` only reads the local store, but whether the answering app
    sees a configured car depends on its ``.env`` and token file; a fixed
    not-configured answer keeps every Devices test independent of that.
    """

    page.route(
        "**/api/tesla",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"configured":false,"sampler_enabled":false,"usable_kwh":60,'
                 '"sample":null,"state":null,"awake":false,"checked_at":null}',
        ),
    )


def stub_charger_api(page: Page) -> None:
    """Keep the charger cards hidden unless a test installs ``mock_charger``."""
    page.route("**/api/charger", lambda route: route.fulfill(
        status=200, content_type="application/json", body='{"configured":false,"reading":null}',
    ))


def stub_tesla_settings_api(page: Page) -> None:
    """Answer Settings › Tesla and charger from a fixed body, not the app's own store."""
    page.route("**/api/settings/tesla", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(tesla_settings_body()),
    ) if route.request.method == "GET" else route.fallback())
    page.route("**/api/settings/ev-savings", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(ev_savings_settings_body()),
    ) if route.request.method == "GET" else route.fallback())


SCENES_BODY = (
    '{"scenes":['
    '{"id":"leave","label":"Leave","steps":["Blinds down","AC off","Alarm full"]},'
    '{"id":"arrive","label":"Arrive","steps":["Blinds up","Alarm off"]},'
    '{"id":"night","label":"Night","steps":["Blinds down","Alarm perimeter"]}]}'
)


def stub_scenes_api(page: Page) -> None:
    """Fixed Home scenes, and a run that never reaches the server.

    ``POST /api/scenes/{id}`` really moves the blinds, the AC and the alarm, so
    no browser test may let one through; and the list follows the answering
    app's ``home_scenes.json``, which a fixed answer keeps out of the shots.
    Tests that run a scene install their own route over this one.
    """

    def handle(route: Route) -> None:
        if route.request.method != "GET":
            route.fulfill(status=503, content_type="application/json",
                          body='{"detail":"scenes not stubbed"}')
            return
        route.fulfill(status=200, content_type="application/json", body=SCENES_BODY)

    page.route("**/api/scenes", handle)
    page.route("**/api/scenes/*", handle)


def google_connection_body(state: str, **over: object) -> str:
    """One synthetic ``GET /api/google/connection`` reply in ``state``."""
    entry = {
        "id": "calendar", "label": "Google Calendar", "state": state,
        "account": None, "scopes": [], "last_success": None,
        "consent_command": "python -m src.google_oauth --token synthetic.json --scope calendar.events",
    }
    return json.dumps({"connections": [{**entry, **over}]})


def stub_google_connection_api(page: Page) -> None:
    """Never let opening Settings ask Google about a real token.

    The real route probes Google once per Settings visit, so an app adopted with
    ``E2E_LIVE=1`` would make a live call. Tests of the row install their own
    route over this one.
    """
    page.route(
        "**/api/google/connection",
        lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=google_connection_body("missing"),
        ),
    )


def install_baseline_stubs(page: Page) -> None:
    """Install every always-on stub on ``page`` (again, after a flow reset)."""
    stub_home_assistant_api(page)
    stub_circuits_api(page)
    stub_network_api(page)
    stub_tesla_api(page)
    stub_charger_api(page)
    stub_tesla_settings_api(page)
    stub_scenes_api(page)
    stub_google_connection_api(page)


@pytest.fixture(autouse=True)
def _baseline_stubs(page: Page) -> None:
    install_baseline_stubs(page)


@pytest.fixture(autouse=True)
def _no_unstubbed_writes(page: Page) -> Iterator[None]:
    """Fail a test whose page sent a write that no stub answered."""
    refused: List[str] = []
    refuse_unstubbed_writes(page.context, refused)
    yield
    assert not refused, (
        "unstubbed write(s) refused before they reached the server -- stub each one: "
        f"{sorted(set(refused))}"
    )

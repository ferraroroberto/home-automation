"""Settings: the inset-group page, its sheets, and the cards behind its rows.

Settings is the vendored settings-group page: a sentence-case label per group,
one row per setting with its value muted and a chevron, each row opening an
instant sheet that holds what its closed card held before. The flow proves
that shape at phone width, that every row reaches its controls, and then the
cards behind the rows: the boost coordinator's persisted and refused values,
the PV system's rows, validation and horizon editor, and the text-size
control.
"""

from __future__ import annotations

import json
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._app import boot_home, open_settings, open_settings_sheet
from tests.e2e._flow import run_flow
from tests.e2e._geometry import assert_no_horizontal_overflow
from tests.e2e._surface import surface
from tests.e2e.fixtures.stubs import google_connection_body
from tests.e2e.fixtures.tesla import tesla_settings_body

GROUPS = ["Display", "Notifications", "Home & people", "Energy", "Tesla and charger", "Voice", "Google", "Security", "Data structure", "Updates", "Diagnostics"]


# The sheets this test is the first (or only) to open; the rest are captured by
# the tests that exercise them.
_SHEET_SURFACES = {
    "notifyAlarmSheet": "settings.notify-alarm-sheet",
    "notifyUpsSheet": "settings.notify-ups-sheet",
    "searxngSheet": "settings.searxng-sheet",
    "teslaCollectionSheet": "settings.tesla-collection-sheet",
    "teslaBudgetSheet": "settings.tesla-budget-sheet",
    "contractedPowerSheet": "energy.contracted-power-sheet",
}


def _route_notify_prefs(page: Page) -> None:
    alarm = {"schedule_arm": True, "intrusion": True}
    page.route("**/api/security/notify-prefs", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"prefs": alarm, "telegram_configured": True}),
    ))
    page.route("**/api/ups/notify-prefs", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({"prefs": {"power_lost": True}, "telegram_configured": False}),
    ))
    page.route("**/api/energy/contracted-power", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps({
            "contracted_power_kw": 4.6, "tariff_configured": True,
            "curve": [{"up_to": 1.13, "seconds": 3600}, {"up_to": None, "seconds": 20}],
            "prefs": {"enabled": True, "warn_fraction": 0.5, "telegram": True, "voice": True},
            "telegram_configured": True,
        }),
    ))


def _settings_is_inset_groups_and_every_row_opens_its_sheet(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    _route_notify_prefs(page)
    boot_home(page, base_url)
    open_settings(page)

    pane = page.locator("#paneSettings")
    expect(pane.locator(".settings-group-label")).to_have_text(GROUPS)
    # No closed cards left: every setting is a row or inline.
    expect(pane.locator("details")).to_have_count(0)

    # Values read without opening anything.
    expect(page.locator("#notifyAlarmValue")).to_have_text("2 of 7 on")
    expect(page.locator("#notifyUpsValue")).to_have_text("Telegram not set up")
    expect(page.locator("#contractedPowerValue")).to_have_text("4.6 kW · warning on")

    # Every chevron ends on its card's inner edge, a row with no value too.
    edges = page.evaluate("""() => [...document.querySelectorAll('#paneSettings button.settings-row')]
      .map((row) => [row.querySelector('.settings-row-chevron').getBoundingClientRect().right,
                     row.closest('.settings-group').getBoundingClientRect().right])""")
    assert edges and all(abs(card - chevron - 16) <= 1 for chevron, card in edges), edges

    # The two settings changed in place stay inline.
    expect(pane.locator("#textSizeControl")).to_be_visible()
    expect(pane.get_by_role("switch", name="Record navigation log")).to_be_visible()
    surface(page, "settings.root")

    rows = pane.locator("[data-settings-sheet]")
    assert rows.count() == 15
    for index in range(rows.count()):
        row = rows.nth(index)
        sheet_id = row.get_attribute("data-settings-sheet")
        box = row.bounding_box()
        assert box is not None and box["height"] >= 44, (sheet_id, box)
        row.click()
        sheet = page.locator(f"#{sheet_id}")
        expect(sheet).to_be_visible()
        expect(sheet).to_have_attribute("data-save-model", "instant")
        if sheet_id in _SHEET_SURFACES:
            surface(page, _SHEET_SURFACES[sheet_id])
        sheet.locator("[data-sheet-done]").click()
        expect(sheet).to_be_hidden()
        # Focus goes back to the row that opened it.
        expect(row).to_be_focused()


def _a_password_is_set_from_its_sheet_and_offers_a_restart_only_when_reported(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """The route is stubbed: the suite's instance is shared, so it keeps no password."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    server = {"configured": False, "restart_needed": False}
    posts: list = []

    def password_route(route) -> None:
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data or "{}"))
            server["configured"] = True
            body = {"restart_needed": server["restart_needed"]}
        else:
            body = {"configured": server["configured"]}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/security/password", password_route)
    boot_home(page, base_url)
    open_settings(page)

    row = page.locator("#securityPasswordRow")
    state = row.locator("[data-security-password-state]")
    expect(state).to_have_text("Not set")
    surface(page, "shared.security")

    sheet = page.locator('dialog[data-surface="shared.set-password"]')
    save = sheet.locator(".security-password-save")

    def enter(first: str, second: str) -> None:
        row.click()
        expect(sheet).to_be_visible()
        sheet.locator(".security-password-new").fill(first)
        sheet.locator(".security-password-confirm").fill(second)
        save.click()

    enter("2468-2468", "2469-2469")
    expect(sheet.locator(".security-password-error")).to_have_text("The two passwords differ")
    assert posts == []
    surface(page, "shared.set-password")
    assert_no_horizontal_overflow(page)
    sheet.locator(".detail-close").click()

    enter("2468-2468", "2468-2468")
    expect(sheet.locator(".security-password-hint")).to_have_text(
        "Sign-ins use the new password from now on."
    )
    expect(sheet.get_by_role("button", name="Restart now")).to_be_hidden()
    sheet.get_by_role("button", name="Done").click()
    expect(state).to_have_text("Set")
    assert posts == [{"password": "2468-2468"}]

    # A reported restart goes through the app's own restart sheet, which still asks first.
    server["restart_needed"] = True
    enter("1357-1357", "1357-1357")
    sheet.get_by_role("button", name="Restart now").click()
    restart = page.locator('dialog[data-surface="app.restart-sheet"]')
    expect(restart).to_be_visible()
    restart.locator(".detail-close").click()


@pytest.mark.chromium_only
def _update_automatically_is_off_by_default_and_shows_what_the_server_kept(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    kept = {"enabled": False}
    posts: list = []

    def auto_update(route) -> None:
        if route.request.method == "POST":
            posts.append(json.loads(route.request.post_data or "{}"))
            kept["enabled"] = posts[-1]["enabled"]
        route.fulfill(status=200, content_type="application/json", body=json.dumps(kept))

    page.route("**/api/restart/auto-update", auto_update)
    boot_home(page, base_url)
    open_settings(page)

    row = page.locator("#autoUpdateRow")
    switch = row.get_by_role("switch", name="Update automatically")
    expect(row).to_be_visible()
    expect(switch).to_have_attribute("aria-checked", "false")

    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    assert posts == [{"enabled": True}]


def _google_row_states_its_connection_and_the_sheet_how_to_reconnect(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    answers = [
        {"status": 200, "body": google_connection_body(
            "connected", account="s***@example.com", scopes=["calendar.events"],
        )},
        {"status": 500, "body": "{}"},
        {"status": 200, "body": google_connection_body("missing")},
    ]
    page.route("**/api/google/connection", lambda route: route.fulfill(
        content_type="application/json", **answers.pop(0),
    ))
    boot_home(page, base_url)
    open_settings(page)

    row = page.locator("#googleConnection .google-connection-row")
    expect(row).to_have_attribute("data-state", "connected")
    expect(row).to_contain_text("Google Calendar")
    box = row.bounding_box()
    assert box is not None and box["height"] >= 44, box
    assert_no_horizontal_overflow(page)
    surface(page, "settings.google")

    # Each visit to Settings reads again; a refused read is Unknown, never the
    # state the row showed before.
    for state, word in (("unknown", "Unknown"), ("missing", "Missing")):
        page.locator("#paneSettings .settings-page-close").click()
        open_settings(page)
        expect(row).to_have_attribute("data-state", state)
        expect(row).to_contain_text(word)

    row.click()
    sheet = page.locator("dialog.google-connection-sheet")
    expect(sheet).to_be_visible()
    expect(sheet.locator(".google-connection-command")).to_contain_text("--scope calendar.events")
    surface(page, "settings.google-detail")
    sheet.get_by_role("button", name="Done").click()
    expect(sheet).to_be_hidden()


_TESLA_LEGS = [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")]


def _tesla_section_shows_collection_budget_and_charger(
    leg, page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    width, theme = leg
    page.set_viewport_size({"width": width, "height": 844})
    # term-app-exempt: the app's own theme storage key, which its boot script reads
    page.add_init_script(f"localStorage.setItem('home-automation.theme', {json.dumps(theme)})")
    mock_api(sample_units)
    mock_energy()
    boot_home(page, base_url)
    open_settings(page)
    assert page.evaluate("document.documentElement.dataset.theme") == theme

    values = {
        "#teslaCollectionValue": "On · 4 / 30 min", "#teslaBudgetValue": "$2.42 of $10",
        "#teslaChargerValue": "V2C Trydan", "#teslaChargerHint": "Connected",
    }
    for selector, text in values.items():
        shown = page.locator(selector)
        expect(shown).to_have_text(text)
        assert shown.evaluate("e => e.scrollWidth <= e.clientWidth"), selector
    page.locator("#teslaChargerValue").scroll_into_view_if_needed()
    assert_no_horizontal_overflow(page)
    surface(page, "settings.tesla-charger")

    page.locator('[data-settings-sheet="teslaCollectionSheet"]').click()
    for selector, text in (("#teslaClientSecret", "Set"), ("#teslaLogin", "Not set")):
        expect(page.locator(selector)).to_have_text(text)
    for selector, value in (
        ("#teslaActiveMin", "4"), ("#teslaIdleMin", "30"), ("#teslaUsableKwh", "60"), ("#teslaHomeRadius", "150"),
    ):
        expect(page.locator(selector)).to_have_value(value)
    assert_no_horizontal_overflow(page)
    page.locator("#teslaCollectionSheet [data-sheet-done]").click()

    page.locator('[data-settings-sheet="teslaBudgetSheet"]').click()
    expect(page.locator("#teslaBudgetPct")).to_have_value("80")
    expect(page.locator("#teslaBudgetLimit")).to_have_text("4,000 · $8.00")
    expect(page.locator("#teslaToday")).to_have_text("41 · $0.08")
    expect(page.locator("#teslaMonth")).to_have_text("1,210 · $2.42")
    expect(page.locator("#teslaProjected")).to_have_text("2,400 · $4.80")
    expect(page.locator("#teslaGuardNote")).to_contain_text("On course")
    assert_no_horizontal_overflow(page)


@pytest.mark.chromium_only
def _tesla_settings_save_one_field_and_roll_back_a_refused_one(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    body, puts = tesla_settings_body(), []

    def answer(route) -> None:
        if route.request.method == "PUT":
            puts.append(json.loads(route.request.post_data or "{}"))
            if "usable_kwh" in puts[-1]:
                route.fulfill(status=400, content_type="application/json", body='{"detail": "refused"}')
                return
            body["settings"].update(puts[-1])
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/settings/tesla", answer)
    boot_home(page, base_url)
    open_settings_sheet(page, "teslaCollectionSheet")

    idle = page.locator("#teslaIdleMin")
    idle.fill("60")
    idle.press("Tab")
    expect(page.locator("#teslaCollectionValue")).to_have_text("On · 4 / 60 min")
    page.locator("#teslaEnabled").click()
    expect(page.locator("#teslaCollectionValue")).to_have_text("Off")

    # Out of range is refused in the page; a refusal by the server rolls back too.
    idle.fill("0")
    idle.press("Tab")
    expect(page.locator("#teslaIdleMinError")).to_have_text("Enter a number from 1 to 360")
    expect(idle).to_have_value("0")
    battery = page.locator("#teslaUsableKwh")
    battery.fill("70")
    battery.press("Tab")
    expect(battery).to_have_value("60")
    assert puts == [{"idle_interval_s": 3600}, {"enabled": False}, {"usable_kwh": 70}]


@pytest.mark.chromium_only
def _tesla_budget_says_slowed_paused_or_unknown(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    body = tesla_settings_body()
    page.route("**/api/settings/tesla", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(body),
    ))
    boot_home(page, base_url)
    slowed = {**body["budget"], "guard": "slowed", "active_interval_s": 900, "idle_interval_s": 2700}
    value, note = page.locator("#teslaBudgetValue"), page.locator("#teslaGuardNote")
    for budget, shown, said in (
        (slowed, "Slowed · $2.42 of $10", "every 15 min while driving or charging, 45 min while parked"),
        ({**slowed, "guard": "paused"}, "Paused · $2.42 of $10", "not read until next month"),
        (None, "Unknown", "could not be read"),
    ):
        body["budget"] = budget
        open_settings(page)
        expect(value).to_have_text(shown)
        expect(value).to_have_attribute("data-tone", "attention")
        assert value.evaluate("e => e.scrollWidth <= e.clientWidth"), shown
        expect(note).to_contain_text(said)
        page.locator("#paneSettings .settings-page-close").click()


def _column(name: str, pk: int = 0) -> Dict:
    return {"name": name, "type": "INTEGER", "pk": pk, "not_null": False, "generated": False}


_DATABASES = [
    {"id": "energy", "label": "Energy history", "state": "ok", "reason": None,
     "tables": [
         {"name": "meters", "kind": "table", "indexes": [], "columns": [_column("id", 1)]},
         {"name": "samples", "kind": "table", "indexes": [],
          "columns": [_column("id", 1), _column("meter_id")]},
     ],
     "links": [{"from": "samples", "columns": ["meter_id"], "to": "meters", "to_columns": ["id"],
                "kind": "inferred", "one": False, "optional": True, "known": True}]},
    {"id": "tesla", "label": "Tesla history", "state": "unknown", "reason": "missing",
     "tables": None, "links": None},
]

def _measurements_row_says_saved_stopped_or_unknown(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """The row never reads as saved when the server says otherwise or not at all."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    boot_home(page, base_url)
    # The page's clock, not this process's: a shared context keeps the clock an
    # earlier test moved ahead, and the age is worked out in the page.
    now = page.evaluate("Math.floor(Date.now() / 1000)")
    answer: Dict = {}
    page.route("**/api/measurements/freshness", lambda route: route.fulfill(
        status=answer["status"], content_type="application/json", body=json.dumps(answer["body"]),
    ))

    def sources(circuit: str, rest: str = "ok") -> List[Dict]:
        return [
            {"id": name, "newest_ts": now - 130, "last_saved_day": "2026-01-05", "state": state}
            for name, state in (("hvac", rest), ("circuit", circuit), ("energy", rest))
        ]

    value, hint = page.locator("#measurementsValue"), page.locator("#measurementsHint")
    for status, body, shown, said in (
        (200, {"state": "ok", "sources": sources("ok")}, "2 min ago", "5 Jan"),
        (200, {"state": "stale", "sources": sources("stale")}, "Stopped", "Circuits"),
        (200, {"state": "stale", "sources": sources("stale", "stale")}, "Stopped", "AC, circuits, energy"),
        (200, {"state": "unknown", "sources": sources("unknown", "unknown")}, "Unknown", "AC, circuits, energy"),
        (500, {}, "Unknown", "No answer"),
    ):
        answer.update(status=status, body=body)
        boot_home(page, base_url)
        open_settings(page)
        expect(value).to_have_text(shown)
        expect(hint).to_contain_text(said)
        if shown != "2 min ago":
            expect(value).to_have_attribute("data-tone", "attention")
        for text in (value, hint):  # nothing is cut off at phone width
            assert text.evaluate("e => e.scrollWidth <= e.clientWidth"), shown
        assert_no_horizontal_overflow(page)
    surface(page, "settings.data-freshness")


# A plain-http page has no clipboard API. The copy event says what was taken.
_NO_CLIPBOARD_API = """() => {
  Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
  document.addEventListener('copy', () => { window.__copied = document.activeElement.value || ''; });
}"""


def _data_structure_rows_open_a_sheet_and_copy_mermaid_without_a_clipboard_api(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """The viewer's own behaviour is proven in project-scaffolding; this proves
    the app's wiring leaves it whole. ``/api/schema`` is stubbed."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    page.route("**/api/schema", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({"databases": _DATABASES}),
    ))
    boot_home(page, base_url)
    open_settings(page)

    rows = page.locator("#dataStructure .data-structure-row")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("2 tables")
    expect(rows.last).to_contain_text("Unknown")
    box = rows.first.bounding_box()
    assert box is not None and box["height"] >= 44, box
    assert_no_horizontal_overflow(page)
    surface(page, "settings.data-structure")

    rows.first.click()
    sheet = page.locator("dialog.data-structure-sheet")
    expect(sheet).to_contain_text("samples")
    page.evaluate(_NO_CLIPBOARD_API)
    sheet.locator(".schema-copy").click()
    page.wait_for_function("() => (window.__copied || '').startsWith('erDiagram')")
    sheet.locator('[data-view="diagram"]').click()
    expect(sheet.locator(".schema-box")).to_have_count(2)
    surface(page, "settings.data-structure-sheet")
    viewport = page.viewport_size
    assert viewport is not None
    for part in (sheet, sheet.locator(".schema-done")):
        box = part.bounding_box()
        assert box is not None and box["x"] >= 0 and box["y"] >= 0, box
        assert box["x"] + box["width"] <= viewport["width"], box
        assert box["y"] + box["height"] <= viewport["height"], box
    assert page.evaluate("(b => b.scrollWidth <= b.clientWidth)(document.querySelector('.schema-body'))")

    sheet.locator('.schema-box[data-table="samples"]').click()
    expect(sheet.locator(".schema-title")).to_have_text("samples")
    expect(sheet.locator(".schema-link")).to_contain_text("Inferred from the column name")
    sheet.locator(".schema-done").click()
    expect(sheet).to_be_hidden()

    rows.last.click()
    expect(sheet).to_contain_text("does not exist yet, or was moved")
    sheet.locator(".schema-close").click()
    expect(sheet).to_be_hidden()


def _boot_boost_card(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, **energy_kwargs,
) -> None:
    mock_api(sample_units)
    mock_energy(**energy_kwargs)
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector("#paneHome", state="visible")
    # Settings since #779 (moved off the Energy tab), a sheet since #886.
    open_settings_sheet(page, "boostCoordSheet")


@pytest.mark.chromium_only
def _stored_values_read_in_the_summary_and_populate_the_fields(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    _boot_boost_card(
        page, base_url, sample_units, mock_api, mock_energy,
        boost_coord={
            "settle_interval_s": 900,
            "admission_margin_w": 250.0,
            "hard_deficit_w": 1500.0,
        },
    )
    # The two knobs that decide how fast the fleet ramps, in the header.
    expect(page.locator("#boostCoordSummary")).to_have_text("15 min · +250 W")
    # Seconds on the wire, minutes on screen — that conversion is the card's.
    expect(page.locator("#boostSettleMin")).to_have_value("15")
    expect(page.locator("#boostHardDeficit")).to_have_value("1500")
    # The floor is served, not hand-copied into the frontend.
    expect(page.locator("#boostSettleMin")).to_have_attribute("data-min", "5")
    surface(page, "energy.boost-coord-sheet")


@pytest.mark.chromium_only
def _editing_the_settle_interval_and_margin_persists_and_updates_the_summary(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    _boot_boost_card(page, base_url, sample_units, mock_api, mock_energy)
    expect(page.locator("#boostCoordSummary")).to_have_text("5 min · +0 W")

    page.locator("#boostSettleMin").fill("12")
    page.locator("#boostSettleMin").press("Tab")

    expect(page.locator("#boostCoordSummary")).to_have_text("12 min · +0 W")
    # Reflected back from the PUT response, i.e. actually persisted.
    expect(page.locator("#boostSettleMin")).to_have_value("12")

    page.locator("#boostAdmissionMargin").fill("300")
    page.locator("#boostAdmissionMargin").press("Tab")

    expect(page.locator("#boostCoordSummary")).to_have_text("12 min · +300 W")


@pytest.mark.chromium_only
def _out_of_range_values_are_refused_and_rolled_back(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """The settle floor is physical — the solar meter only publishes every 5
    minutes — so a shorter interval, like a negative margin, must explain
    itself, not be silently clamped."""
    _boot_boost_card(
        page, base_url, sample_units, mock_api, mock_energy,
        boost_coord={"settle_interval_s": 600, "admission_margin_w": 100.0},
    )

    page.locator("#boostSettleMin").fill("2")
    page.locator("#boostSettleMin").press("Tab")

    # The row says why, keeps what was typed and saves nothing.
    expect(page.locator("#boostSettleMinError")).to_have_text("Enter a whole number from 5 to 60")
    expect(page.locator("#boostSettleMin")).to_have_value("2")
    expect(page.locator("#boostCoordSummary")).to_have_text("10 min · +100 W")

    page.locator("#boostAdmissionMargin").fill("-50")
    page.locator("#boostAdmissionMargin").press("Tab")

    expect(page.locator("#boostAdmissionMarginError")).to_contain_text("whole number from 0")
    expect(page.locator("#boostCoordSummary")).to_have_text("10 min · +100 W")


def _boot_pv_system(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, **energy_kwargs,
) -> None:
    mock_api(sample_units)
    mock_energy(**energy_kwargs)
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector("#paneHome", state="visible")
    # Visit Energy first: its entry loads the forecast card whose params line
    # the editor's saves are checked against. The editor itself moved off the
    # Energy tab into Settings in #779.
    page.locator("#tabEnergy").click()
    page.wait_for_selector("#paneEnergy", state="visible")
    open_settings_sheet(page, "pvSystemSheet")  # a Settings sheet since #886


@pytest.mark.chromium_only
def _card_renders_a_summary_row_per_panel_row(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    _boot_pv_system(
        page, base_url, sample_units, mock_api, mock_energy,
        pv_arrays=[
            {"kwp": 7.9, "tilt_deg": 15.0, "azimuth_deg": 0.0},
            {"kwp": 0.9, "tilt_deg": 15.0, "azimuth_deg": 180.0},
        ],
    )

    rows = page.locator("#pvArrayList .action-row")
    expect(rows).to_have_count(2)
    expect(rows.first).to_contain_text("7.9 kWp · 15° · S")
    expect(rows.first).to_contain_text("facing south")
    expect(rows.nth(1)).to_contain_text("0.9 kWp · 15° · N")
    # The header carries the system total so the card reads without expanding.
    expect(page.locator("#pvSystemTotal")).to_have_text("8.8 kWp")
    surface(page, "energy.pv-system-sheet")


@pytest.mark.chromium_only
def _empty_config_shows_the_empty_state_not_a_blank_list(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    _boot_pv_system(page, base_url, sample_units, mock_api, mock_energy, pv_arrays=[])

    expect(page.locator("#pvArrayList .empty-state")).to_be_visible()
    expect(page.locator("#pvArrayList")).to_contain_text("No panel rows yet")
    expect(page.locator("#pvArrayAdd")).to_be_visible()
    surface(page, "energy.pv-system-empty")


@pytest.mark.chromium_only
def _adding_a_row_validates_then_updates_the_forecast_and_its_toast(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """One editor session: an invalid tilt is refused against its field, the
    corrected row saves and reaches the forecast, and a later save with no
    estimate available degrades the toast instead of reading undefined/NaN."""
    _boot_pv_system(
        page, base_url, sample_units, mock_api, mock_energy,
        pv_arrays=[{"kwp": 7.9, "tilt_deg": 15.0, "azimuth_deg": 0.0}],
    )
    rows = page.locator("#pvArrayList .action-row")
    dialog = page.locator("#pvArrayDialog")
    toast = page.locator("#toast")
    expect(page.locator("#forecastParams")).to_have_text("7.9 kWp · 15° · S · PR 0.80")

    # A negative tilt is the mistake the azimuth convention invites, so it
    # must explain itself rather than be silently clamped to 0.
    page.locator("#pvArrayAdd").click()
    expect(dialog).to_be_visible()
    page.locator("#pvArrayKwp").fill("1")
    page.locator("#pvArrayTilt").fill("-15")
    page.locator("#pvArraySave").click()

    error = page.locator("#pvArrayTiltError")
    expect(error).to_be_visible()
    expect(error).to_contain_text("between 0 and 90")
    expect(page.locator("#pvArrayTilt")).to_have_attribute("aria-invalid", "true")
    surface(page, "energy.pv-array-dialog")
    # Still open, still one row — nothing was persisted.
    expect(dialog).to_be_visible()
    expect(rows).to_have_count(1)

    page.locator("#pvArrayKwp").fill("0.9")
    page.locator("#pvArrayTilt").fill("15")
    page.locator("#pvArrayAzimuth").fill("180")
    # The convention hint echoes what was typed, in words.
    expect(page.locator("#pvArrayAzimuthEcho")).to_have_text("facing north")
    page.locator("#pvArraySave").click()

    expect(dialog).to_be_hidden()
    expect(rows).to_have_count(2)
    # The whole point: the forecast is now computed from the edited array.
    expect(page.locator("#forecastParams")).to_have_text(
        "7.9 kWp · 15° · S  +  0.9 kWp · 15° · N · PR 0.80"
    )
    # Issue #564: the save toast carries that same recomputed estimate rather
    # than firing before the forecast refetch lands (mock_energy's forecast
    # fixture fixes expected_total_kwh at 12.3, so this is deterministic).
    expect(toast).to_have_text("PV system saved · today's estimate 12.3 kWh")

    # Issue #564: a forecast that comes back unavailable just drops the suffix.
    page.route(
        "**/api/energy/forecast*",
        lambda route: route.fulfill(
            status=200, content_type="application/json",
            body='{"available": false, "reason": "no_config"}',
        ),
    )
    page.locator("#pvArrayAdd").click()
    page.locator("#pvArrayKwp").fill("0.9")
    page.locator("#pvArrayTilt").fill("15")
    page.locator("#pvArrayAzimuth").fill("180")
    page.locator("#pvArraySave").click()

    expect(dialog).to_be_hidden()
    expect(toast).to_have_text("PV system saved")


@pytest.mark.chromium_only
def _horizon_point_editor_opens_from_the_sheet(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    _boot_pv_system(
        page, base_url, sample_units, mock_api, mock_energy,
        pv_arrays=[{"kwp": 7.9, "tilt_deg": 15.0, "azimuth_deg": 0.0}],
    )
    page.locator("#pvHorizonAdd").click()
    expect(page.locator("#pvHorizonDialog")).to_be_visible()
    expect(page.locator("#pvHorizonEditorTitle")).to_have_text("Add horizon point")
    surface(page, "energy.pv-horizon-dialog")


# design.md text-size: 93.75% / 100% / 112.5% of the 16px UA root.
_ROOT_PX = {"small": 15.0, "default": 16.0, "large": 18.0}


_STORAGE_KEY = "home-automation.textsize"  # term-app-exempt: this app's fixed identifier


def _root_px(page: Page) -> float:
    return float(
        page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
    )


def _boot_settings(page: Page, base_url: str, mocks: List[Callable]) -> None:
    for install in mocks:
        install()
    boot_home(page, base_url)
    open_settings(page)


@pytest.mark.chromium_only
def _each_step_changes_root_font_size_and_persists_across_reload(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_security: Callable, mock_presence: Callable,
) -> None:
    _boot_settings(
        page, base_url,
        [lambda: mock_api(sample_units), mock_energy, mock_security, mock_presence],
    )
    control = page.locator("#textSizeControl")
    expect(control).to_be_visible()
    # Nothing stored yet: the Default step is the pressed one.
    assert page.evaluate("document.documentElement.dataset.textsize") == "default"
    assert _root_px(page) == _ROOT_PX["default"]
    expect(control.locator('[data-textsize="default"]')).to_have_attribute(
        "aria-pressed", "true"
    )

    seen = {}
    for step in ("small", "large", "default"):
        control.locator(f'[data-textsize="{step}"]').click()
        expect(control.locator(f'[data-textsize="{step}"]')).to_have_attribute(
            "aria-pressed", "true"
        )
        seen[step] = _root_px(page)
        assert seen[step] == _ROOT_PX[step], f"{step}: root font-size {seen[step]}px"
        assert page.evaluate("k => localStorage.getItem(k)", _STORAGE_KEY) == step
    assert seen["small"] < seen["default"] < seen["large"]

    # Persistence: Large survives a reload, and is on the root before any module
    # has run (the boot script, not the binding, is what stamps it).
    control.locator('[data-textsize="large"]').click()
    page.reload(wait_until="load")
    assert page.evaluate("document.documentElement.dataset.textsize") == "large"
    assert _root_px(page) == _ROOT_PX["large"]
    page.wait_for_selector("#paneHome", state="visible")
    open_settings(page)
    expect(page.locator('#textSizeControl [data-textsize="large"]')).to_have_attribute(
        "aria-pressed", "true"
    )


def _large_text_does_not_overflow_the_phone_viewport(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_security: Callable, mock_presence: Callable,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.add_init_script(
        f"try {{ localStorage.setItem('{_STORAGE_KEY}', 'large'); }} catch (e) {{}}"
    )
    _boot_settings(
        page, base_url,
        [lambda: mock_api(sample_units), mock_energy, mock_security, mock_presence],
    )
    assert _root_px(page) == _ROOT_PX["large"]
    assert_no_horizontal_overflow(page)
    control = page.locator("#textSizeControl")
    box = control.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390


def test_settings(
    page: Page, base_url: str, request: pytest.FixtureRequest,
) -> None:
    """Settings: inset groups and every row's sheet, data structure, boost coordinator card, PV system card, text size."""
    run_flow(
        request, page, base_url,
        _settings_is_inset_groups_and_every_row_opens_its_sheet,
        _a_password_is_set_from_its_sheet_and_offers_a_restart_only_when_reported,
        _update_automatically_is_off_by_default_and_shows_what_the_server_kept,
        _google_row_states_its_connection_and_the_sheet_how_to_reconnect,
        _data_structure_rows_open_a_sheet_and_copy_mermaid_without_a_clipboard_api,
        *[(_tesla_section_shows_collection_budget_and_charger, {"leg": leg}) for leg in _TESLA_LEGS],
        _tesla_settings_save_one_field_and_roll_back_a_refused_one,
        _tesla_budget_says_slowed_paused_or_unknown,
        _measurements_row_says_saved_stopped_or_unknown,
        _stored_values_read_in_the_summary_and_populate_the_fields,
        _editing_the_settle_interval_and_margin_persists_and_updates_the_summary,
        _out_of_range_values_are_refused_and_rolled_back,
        _card_renders_a_summary_row_per_panel_row,
        _empty_config_shows_the_empty_state_not_a_blank_list,
        _adding_a_row_validates_then_updates_the_forecast_and_its_toast,
        _horizon_point_editor_opens_from_the_sheet,
        _each_step_changes_root_font_size_and_persists_across_reload,
        _large_text_does_not_overflow_the_phone_viewport,
    )

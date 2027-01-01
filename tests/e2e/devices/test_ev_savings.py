"""The Car card's Savings and Savings inputs sheets.

Savings at phone and desktop widths in light and dark: the totals, what is
unknown, both cars by category, the monthly chart and every charge with its
place, energy, rate and cost. Savings inputs at the same widths and themes: one
value per row on the right edge, saved and cleared one at a time.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e._app import boot_home
from tests.e2e._flow import run_flow
from tests.e2e._geometry import assert_no_horizontal_overflow
from tests.e2e._surface import surface
from tests.e2e.fixtures.ev_savings import ev_savings_body, ev_savings_settings_body

# term-app-exempt: the app's own theme storage key, which its boot script reads
_THEME_KEY = "home-automation.theme"
_LEGS = [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")]


def _open_savings(page: Page, base_url: str, body: Dict) -> None:
    page.route("**/api/tesla/savings", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(body)))
    boot_home(page, base_url)
    page.locator("#tabIot").click()
    page.locator("#evSavingsOpen").click()
    expect(page.get_by_test_id("ev-savings-sheet")).to_be_visible()
    expect(page.locator("dialog[open]")).to_have_count(1)


def _sheet_shows_totals_gaps_and_every_charge(
    leg, page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    width, theme = leg
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    _open_savings(page, base_url, ev_savings_body())
    assert page.evaluate("document.documentElement.dataset.theme") == theme

    expect(page.locator("#evSavingsBody")).to_have_attribute("data-state", "ready")
    expect(page.locator("#evStatSaved")).to_have_text("≤ €180partial · 1 charge not priced")
    expect(page.locator("#evStatKm")).to_have_text("2,000 km")
    expect(page.locator("#evSavingsCaption")).to_contain_text("partly estimated")
    expect(page.get_by_test_id("ev-savings-gaps")).to_have_text(
        "Not known yet: previous car insurance, a Supercharger bill (1 charge). "
        "Left out of the totals for both cars: insurance.")
    expect(page.get_by_test_id("ev-savings-bills")).to_have_text(
        "Supercharger bills: scope missing. Log in to Tesla again to allow charging history.")

    rows = page.get_by_test_id("ev-savings-table").locator("tbody tr")
    expect(rows.nth(0)).to_have_text("Energy≥ €80partial€210≤ €130partial")
    expect(rows.nth(1)).to_have_text("Insurance€82UnknownUnknown")
    expect(rows.last).to_have_text("Total≥ €104partial€284≤ €180partial")

    charges = page.get_by_test_id("ev-charge-list").locator(".action-row")
    expect(charges.locator(".action-row-title")).to_have_text(["Home", "Supercharger", "Before recording"])
    expect(charges.nth(0)).to_contain_text("own solar 12.0 kWh at the export price, €0.050/kWh")
    # The split is read whole: the line wraps instead of ending in an ellipsis.
    meta = charges.nth(0).locator(".action-row-meta")
    assert meta.evaluate("(el) => [el, ...el.children].every((n) => n.scrollWidth <= n.clientWidth + 1 || "
                         "getComputedStyle(n).display === 'inline')")
    assert meta.evaluate("(el) => el.getBoundingClientRect().height > 1.5 * parseFloat(getComputedStyle(el).fontSize)")
    expect(charges.nth(1).locator(".ev-charge-cost")).to_have_text("No price")
    expect(charges.nth(2)).to_contain_text("estimated")
    expect(charges.nth(2).locator(".ev-charge-cost")).to_have_text("~€21.30")
    page.wait_for_function("() => window.Chart && Chart.getChart(document.getElementById('evSavingsChart'))")
    fixed = page.evaluate("Chart.getChart(document.getElementById('evSavingsChart')).data.datasets[1].data")
    assert fixed == [12, 12]  # insurance is unknown for the previous car, so it is in neither bar
    assert_no_horizontal_overflow(page)
    surface(page, "iot.ev-savings-sheet")


def _a_rate_adds_the_opportunity_cost(
    leg, page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    width, theme = leg
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    _open_savings(page, base_url, ev_savings_body(opportunity=True))
    expect(page.locator("#evStatSaved")).to_contain_text("≤ €80")
    rows = page.get_by_test_id("ev-savings-table").locator("tbody tr")
    expect(rows.nth(4)).to_have_text("Opportunity cost€100€0-€100")
    page.wait_for_function("() => window.Chart && Chart.getChart(document.getElementById('evSavingsChart'))")
    series = page.evaluate("Chart.getChart(document.getElementById('evSavingsChart')).data.datasets"
                           ".map((d) => [d.label, d.data])")
    assert series[4] == ["Opportunity cost", [50, 50]] and series[1][1] == [12, 12]
    assert_no_horizontal_overflow(page)


@pytest.mark.chromium_only
def _unknown_energy_leaves_the_totals_unknown(
    page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    body = copy.deepcopy(ev_savings_body())
    body.update(saved_eur=None, after_eur=None, before_eur=None, break_even={"state": "unknown", "date": None},
                partial_charges=0)
    _open_savings(page, base_url, body)
    expect(page.locator("#evStatSaved")).to_have_text("Unknown")
    expect(page.locator("#evStatBreakEven")).to_have_text("Unknown")


def _free_before_recording_lists_no_such_row(
    leg, page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    width, theme = leg
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    _open_savings(page, base_url, ev_savings_body(free_before_recording=True))
    expect(page.locator("#evSavingsBody")).to_have_attribute("data-state", "ready")
    titles = page.get_by_test_id("ev-charge-list").locator(".action-row .action-row-title")
    expect(titles).to_have_text(["Home", "Supercharger"])
    expect(page.locator("#evSavingsCaption")).not_to_contain_text("partly estimated")
    assert_no_horizontal_overflow(page)


def _a_named_gap_opens_its_input_and_the_price_clears_it(leg, page: Page, base_url: str) -> None:
    width, theme = leg
    partial = ev_savings_body()
    partial.update(missing=["other_eur_kwh"], unpriced_by_input={"other_eur_kwh": 1})
    partial["charges"][1].update(place="other", needs="other_eur_kwh")
    complete = ev_savings_body()
    complete.update(missing=[], unpriced_by_input={}, partial_charges=0)
    complete["charges"][1].update(place="other", needs=None, cost_eur=12.0, rate_eur_kwh=0.4)
    stored = ev_savings_settings_body()

    def _settings(route: Route) -> None:
        if route.request.method == "PUT":
            stored["inputs"].update(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body=json.dumps(stored))

    page.set_viewport_size({"width": width, "height": 844})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    page.route("**/api/settings/ev-savings", _settings)
    page.route("**/api/tesla/savings", lambda route: route.fulfill(
        status=200, content_type="application/json",
        body=json.dumps(partial if stored["inputs"]["other_eur_kwh"] is None else complete)))
    boot_home(page, base_url)
    page.locator("#tabIot").click()
    page.locator("#evSavingsOpen").click()

    gaps = page.get_by_test_id("ev-savings-gaps")
    link = gaps.get_by_role("button", name="other chargers (1 charge)")
    expect(link).to_be_visible()
    assert link.bounding_box()["height"] >= 44
    assert_no_horizontal_overflow(page)
    link.click()
    field = page.locator("[data-input=other_eur_kwh]")
    expect(field).to_be_focused()
    field.fill("0.4")
    page.locator("#evSavingsInputsSheet [data-sheet-done]").click()

    expect(page.locator("dialog[open]")).to_have_count(1)
    expect(page.locator("#evStatSaved")).to_have_text("€180")
    expect(gaps).not_to_contain_text("Not known yet")
    expect(page.locator("#evSavingsData .savings-partial")).to_have_count(0)
    expect(page.get_by_test_id("ev-charge-list").locator(".status-chip")).to_have_count(0)


def _inputs_are_one_value_per_row(leg, page: Page, base_url: str) -> None:
    width, theme = leg
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    boot_home(page, base_url)
    page.locator("#tabIot").click()
    page.locator("#evSavingsInputsOpen").click()
    expect(page.locator("dialog[open]")).to_have_count(1)
    expect(page.locator("[data-input=ev_price_eur]")).to_have_value("30000")
    assert page.evaluate("document.documentElement.dataset.theme") == theme

    body = page.locator("#evSavingsInputs")
    # The one paragraph explains the opportunity rate, under its choice.
    expect(body.locator('button:not([data-track="date.pick"]), li')).to_have_count(0)
    expect(body.locator("p")).to_have_count(1)
    expect(body.locator("p")).to_contain_text("MSCI World Index, net total return in EUR")
    expect(body.locator("p")).to_contain_text("2006–2025")
    expect(body.locator("p")).to_contain_text("msci.com")
    # The purchase day is the one date: the comparison starts on it.
    expect(body.locator("input[type=date]")).to_have_count(1)
    for title in ("Sale price (EUR)", "Tax incentives (EUR)", "Home charger (EUR)",
                  "Charging before recording (EUR/kWh)"):
        expect(body.locator(".row-control", has_text=title)).to_have_count(1)
    rows = body.evaluate("""(el) => [...el.querySelectorAll('.row-control:not([hidden])')].map((row) => {
      const title = row.querySelector('.settings-row-label').getBoundingClientRect();
      const value = row.querySelector('.settings-row-input, .row-control-input, .settings-row-select');
      const box = value.getBoundingClientRect();
      const style = getComputedStyle(value);
      return { height: row.getBoundingClientRect().height, border: style.borderTopWidth,
               offset: Math.abs((title.top + title.bottom) / 2 - (box.top + box.bottom) / 2) };
    })""")
    assert all(r["height"] >= 44 and r["border"] == "0px" and r["offset"] <= 2 for r in rows), rows
    assert_no_horizontal_overflow(page)
    surface(page, "iot.ev-savings-inputs-sheet")


def _inputs_save_one_field_at_a_time(page: Page, base_url: str) -> None:
    stored = ev_savings_settings_body()
    puts: List[Dict[str, Any]] = []

    def _answer(route: Route) -> None:
        if route.request.method == "PUT":
            puts.append(json.loads(route.request.post_data or "{}"))
            stored["inputs"].update(puts[-1])
        route.fulfill(status=200, content_type="application/json", body=json.dumps(stored))

    page.set_viewport_size({"width": 390, "height": 844})
    page.route("**/api/settings/ev-savings", _answer)
    boot_home(page, base_url)
    page.locator("#tabIot").click()
    page.locator("#evSavingsInputsOpen").click()

    # Only an input a total waits for reads Unknown.
    expect(page.locator("[data-input=old_repair_eur]")).to_have_attribute("placeholder", "Unknown")
    expect(page.locator("[data-input=old_price_eur]")).to_have_attribute("placeholder", "Not set")
    price = page.locator("[data-input=ev_price_eur]")
    expect(price).to_have_value("30000")
    price.fill("28000")
    with page.expect_response("**/api/settings/ev-savings"):
        price.blur()
    price.fill("")
    with page.expect_response("**/api/settings/ev-savings"):
        price.blur()
    fuel = page.locator("[data-input=old_fuel_eur_l]")
    fuel.fill("1.4")
    with page.expect_response("**/api/settings/ev-savings"):
        fuel.blur()
    assert puts == [{"ev_price_eur": 28000}, {"ev_price_eur": None}, {"old_fuel_eur_l": 1.4}]

    # 0 is a price, not an empty input: it is stored, read back on reopening, and cleared to null.
    free = page.locator("[data-input=before_recording_eur_kwh]")
    free.fill("0")
    with page.expect_response("**/api/settings/ev-savings"):
        free.blur()
    page.keyboard.press("Escape")
    expect(page.locator("dialog[open]")).to_have_count(0)
    # Emptied first, so only the reopened sheet's own read can satisfy the check below.
    page.evaluate("document.getElementById('evSavingsInputs').replaceChildren()")
    page.locator("#evSavingsInputsOpen").click()
    expect(free).to_have_value("0")
    free.fill("")
    with page.expect_response("**/api/settings/ev-savings"):
        free.blur()
    assert puts[3:] == [{"before_recording_eur_kwh": 0}, {"before_recording_eur_kwh": None}]

    # The rate: the default is stored as nothing, the other median and Off as numbers, an own one as typed.
    choice = page.locator("[data-input=opportunity_choice]")
    own = page.locator("[data-input=opportunity_rate_pct]")
    expect(choice).to_have_value("")
    expect(own).to_have_count(0)
    for value in ("9.12", "0", ""):
        with page.expect_response("**/api/settings/ev-savings"):
            choice.select_option(value)
    choice.select_option("own")
    own.fill("4.5")
    with page.expect_response("**/api/settings/ev-savings"):
        own.blur()
    assert puts[5:] == [{"opportunity_rate_pct": v} for v in (9.12, 0, None, 4.5)]
    assert_no_horizontal_overflow(page)


def test_ev_savings(
    page: Page, base_url: str, request: pytest.FixtureRequest,
    mock_api: Callable, sample_units: List[Dict], mock_energy: Callable,
    mock_tesla: Callable, sample_tesla: Dict,
) -> None:
    """Savings sheet at phone and desktop widths in both themes, unknown totals, and the inputs that feed it."""
    def _set_up() -> None:
        mock_api(copy.deepcopy(sample_units))
        mock_energy()
        mock_tesla(copy.deepcopy(sample_tesla))

    run_flow(
        request, page, base_url,
        *[(_sheet_shows_totals_gaps_and_every_charge, {"leg": leg}) for leg in _LEGS],
        *[(_a_rate_adds_the_opportunity_cost, {"leg": leg}) for leg in _LEGS],
        _unknown_energy_leaves_the_totals_unknown,
        *[(_free_before_recording_lists_no_such_row, {"leg": leg}) for leg in _LEGS],
        *[(_a_named_gap_opens_its_input_and_the_price_clears_it, {"leg": leg}) for leg in _LEGS],
        *[(_inputs_are_one_value_per_row, {"leg": leg}) for leg in _LEGS],
        _inputs_save_one_field_at_a_time,
        per_step=_set_up,
    )

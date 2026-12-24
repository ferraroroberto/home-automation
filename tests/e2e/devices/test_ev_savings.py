"""The Savings sheet of the car history, and the inputs it is computed from.

Opened from the Car card's history at phone and desktop widths in light and
dark: the totals, what is unknown, both cars by category, the monthly chart and
every charge with its place, energy, rate and cost. The inputs flow saves a
value, a cleared value and a dated record.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e._app import boot_home, open_settings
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
    page.locator("#teslaHistoryOpen").click()
    page.locator("#evSavingsOpen").click()
    expect(page.get_by_test_id("ev-savings-sheet")).to_be_visible()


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
    expect(page.locator("#evStatSaved")).to_have_text("€180")
    expect(page.locator("#evStatKm")).to_have_text("2,000 km")
    expect(page.locator("#evSavingsCaption")).to_contain_text("partly estimated")
    expect(page.get_by_test_id("ev-savings-gaps")).to_have_text(
        "Not known yet: previous car insurance, a Supercharger bill. "
        "Left out of the totals for both cars: insurance.")
    expect(page.get_by_test_id("ev-savings-bills")).to_have_text(
        "Supercharger bills: scope missing. Log in to Tesla again to allow charging history.")

    rows = page.get_by_test_id("ev-savings-table").locator("tbody tr")
    expect(rows.nth(1)).to_have_text("Insurance€82UnknownUnknown")
    expect(rows.last).to_have_text("Total€104€284€180")

    charges = page.get_by_test_id("ev-charge-list").locator(".action-row")
    expect(charges.locator(".action-row-title")).to_have_text(["Home", "Supercharger", "Before recording"])
    expect(charges.nth(0)).to_contain_text("own solar 12.0 kWh at the export price, €0.050/kWh")
    # The split is read whole: the line wraps instead of ending in an ellipsis.
    meta = charges.nth(0).locator(".action-row-meta")
    assert meta.evaluate("(el) => [el, ...el.children].every((n) => n.scrollWidth <= n.clientWidth + 1 || "
                         "getComputedStyle(n).display === 'inline')")
    assert meta.evaluate("(el) => el.getBoundingClientRect().height > 1.5 * parseFloat(getComputedStyle(el).fontSize)")
    expect(charges.nth(1).locator(".ev-charge-cost")).to_have_text("Unknown")
    expect(charges.nth(2)).to_contain_text("estimated")
    expect(charges.nth(2).locator(".ev-charge-cost")).to_have_text("~€21.30")
    page.wait_for_function("() => window.Chart && Chart.getChart(document.getElementById('evSavingsChart'))")
    fixed = page.evaluate("Chart.getChart(document.getElementById('evSavingsChart')).data.datasets[1].data")
    assert fixed == [12, 12]  # insurance is unknown for the previous car, so it is in neither bar
    assert_no_horizontal_overflow(page)
    surface(page, "iot.ev-savings-sheet")


@pytest.mark.chromium_only
def _unknown_energy_leaves_the_totals_unknown(
    page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    body = copy.deepcopy(ev_savings_body())
    body.update(saved_eur=None, ev_eur=None, old_eur=None, break_even={"state": "unknown", "date": None})
    _open_savings(page, base_url, body)
    expect(page.locator("#evStatSaved")).to_have_text("Unknown")
    expect(page.locator("#evStatBreakEven")).to_have_text("Unknown")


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
    open_settings(page)
    expect(page.locator("#evSavingsInputsValue")).to_have_text("7 unknown")
    page.locator("[data-settings-sheet=evSavingsInputsSheet]").click()

    # Only an input a total waits for reads Unknown, as the row counts it.
    expect(page.locator("[data-input=old_repair_eur]")).to_have_attribute("placeholder", "Unknown")
    expect(page.locator("[data-input=old_price_eur]")).to_have_attribute("placeholder", "Not set")
    expect(page.locator("[data-input=other_eur_kwh] li")).to_have_text("Not set")
    price = page.locator("[data-input=ev_price_eur]")
    expect(price).to_have_value("30000")
    price.fill("28000")
    with page.expect_response("**/api/settings/ev-savings"):
        price.blur()
    price.fill("")
    with page.expect_response("**/api/settings/ev-savings"):
        price.blur()
    fuel = page.locator("[data-input=old_fuel_eur_l]")
    fuel.get_by_role("button", name="Add a fuel price record").click()
    fuel.locator("input[type=date]").last.fill("2020-06-01")
    fuel.locator("input[type=number]").last.fill("1.4")
    with page.expect_response("**/api/settings/ev-savings"):
        fuel.locator("input[type=number]").last.blur()
    assert puts == [
        {"ev_price_eur": 28000}, {"ev_price_eur": None},
        {"old_fuel_eur_l": [{"from": "2020-01-15", "value": 1.5}, {"from": "2020-06-01", "value": 1.4}]},
    ]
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
        _unknown_energy_leaves_the_totals_unknown,
        _inputs_save_one_field_at_a_time,
        per_step=_set_up,
    )

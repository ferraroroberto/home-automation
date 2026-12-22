"""The home charger: its Devices card and control sheet, and its meter card on Energy.

Every answer is stubbed (``mock_charger``); the real charger is never reached.
"""

from __future__ import annotations

import json
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._app import boot_home
from tests.e2e._flow import run_flow
from tests.e2e._geometry import assert_no_horizontal_overflow
from tests.e2e._surface import surface

_THEME_KEY = "home-automation.theme"  # term-app-exempt: the app's own theme storage key, which its boot script reads
_LEGS = [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")]


def _open(page: Page, base_url: str, tab: str) -> None:
    boot_home(page, base_url)
    page.locator(f"#tab{tab}").click()
    page.wait_for_selector(f"#pane{tab}", state="visible")


def _figures_fit_on_devices_and_energy(
    leg, page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_charger: Callable, sample_charger: Dict,
) -> None:
    width, theme = leg
    mock_api(sample_units)
    mock_energy()
    mock_charger(sample_charger)
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    _open(page, base_url, "Iot")

    assert page.evaluate("document.documentElement.dataset.theme") == theme
    expect(page.locator("#chargerCard")).to_be_visible()
    figures = {
        "#chargerState": "Charging", "#chargerMode": "Dynamic mode on · set to 16 A",
        "#chargerPower": "3,680 W", "#chargerTime": "1 h 25 min", "#chargerEnergy": "5.2 kWh",
        "#chargerPhases": "L1 16 A · L2 0 A · L3 0 A",
    }
    for selector, text in figures.items():
        shown = page.locator(selector)
        expect(shown).to_have_text(text)
        assert shown.evaluate("e => e.scrollWidth <= e.clientWidth || getComputedStyle(e).display === 'inline'"), selector
    expect(page.locator("#chargerAvatar")).to_have_attribute("data-badge", "up")
    assert_no_horizontal_overflow(page)

    page.locator("#tabEnergy").click()
    expect(page.locator("#chargerMeterCard")).to_be_visible()
    expect(page.locator("#chargerMeterHome")).to_have_text("1,440 W")
    expect(page.locator("#chargerMeterSolar")).to_have_text("6,415 W")
    expect(page.locator("#chargerMeterGridName")).to_have_text("Grid, exporting")
    expect(page.locator("#chargerMeterGrid")).to_have_text("1,295 W")
    assert_no_horizontal_overflow(page)


def _controls_send_one_command_each_and_show_the_answer(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_charger: Callable, sample_charger: Dict,
) -> None:
    mock_api(sample_units)
    mock_energy()
    sent = mock_charger(sample_charger)
    page.set_viewport_size({"width": 390, "height": 844})
    _open(page, base_url, "Iot")
    page.locator("#chargerOpen").click()
    expect(page.locator("#chargerSheet")).to_be_visible()
    surface(page, "iot.charger-sheet")
    assert_no_horizontal_overflow(page)

    page.locator("#chargerCurrentDown").click()
    page.locator("#chargerCurrentDown").click()
    expect(page.locator("#chargerCurrent")).to_have_text("14 A")
    expect(page.locator("#chargerMode")).to_have_text("Dynamic mode on · set to 14 A")
    page.locator("#chargerPause").click()
    expect(page.locator("#chargerPause")).to_have_text("Start")
    expect(page.locator("#chargerDynamic")).to_be_enabled()
    page.locator("#chargerDynamic").click()
    expect(page.locator("#chargerDynamic")).to_have_attribute("aria-checked", "false")
    expect(page.locator("#chargerDynamic")).to_be_enabled()
    assert sent == [{"current_a": 14}, {"paused": True}, {"dynamic": False}]


@pytest.mark.chromium_only
def _a_refused_command_goes_back_to_the_chargers_state(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_charger: Callable, sample_charger: Dict,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_charger(sample_charger)
    page.route("**/api/charger/control", lambda route: route.fulfill(
        status=502, content_type="application/json", body='{"detail":"the charger did not confirm: pause"}',
    ))
    _open(page, base_url, "Iot")
    page.locator("#chargerOpen").click()
    page.locator("#chargerDynamic").click()
    expect(page.locator("#toast")).to_contain_text("Charger not changed")
    expect(page.locator("#chargerDynamic")).to_have_attribute("aria-checked", "true")
    expect(page.locator("#chargerDynamic")).to_be_enabled()


@pytest.mark.chromium_only
def _an_unreachable_charger_is_unknown_and_cannot_be_controlled(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    mock_energy: Callable, mock_charger: Callable, sample_charger: Dict,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_charger({**sample_charger, "reading": None})
    _open(page, base_url, "Iot")
    expect(page.locator("#chargerCard")).to_have_attribute("data-state", "error")
    expect(page.locator("#chargerState")).to_have_text("Unknown")
    for selector in ("#chargerPower", "#chargerEnergy", "#chargerTime"):
        expect(page.locator(selector)).to_have_text("—")
    expect(page.locator("#chargerAvatar")).to_have_attribute("data-badge", "down")
    page.locator("#chargerOpen").click()
    expect(page.locator("#chargerSheetOffline")).to_be_visible()
    for selector in ("#chargerPause", "#chargerDynamic", "#chargerCurrentDown", "#chargerCurrentUp"):
        expect(page.locator(selector)).to_be_disabled()


@pytest.mark.chromium_only
def _no_charger_shows_no_card(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    with page.expect_response("**/api/charger"):
        _open(page, base_url, "Iot")
    expect(page.locator("#chargerCard")).to_be_hidden()
    page.locator("#tabEnergy").click()
    expect(page.locator("#chargerMeterCard")).to_be_hidden()


def test_home_charger(page: Page, base_url: str, request: pytest.FixtureRequest) -> None:
    """Charger: figures on Devices and Energy at both widths and themes, controls, a refusal, unknown, not set up."""
    run_flow(
        request, page, base_url,
        *[(_figures_fit_on_devices_and_energy, {"leg": leg}) for leg in _LEGS],
        _controls_send_one_command_each_and_show_the_answer,
        _a_refused_command_goes_back_to_the_chargers_state,
        _an_unreachable_charger_is_unknown_and_cannot_be_controlled,
        _no_charger_shows_no_card,
    )

"""The car's history sheet: figures, charts and recent sessions from the store.

``#teslaHistorySheet`` opens from the Car card's History link and reads
``GET /api/tesla/history`` and ``/sessions`` (the local store; neither calls
Tesla). The figures test runs at phone and desktop widths in light and dark;
the rest are DOM-state checks and run on Chromium only.
"""

from __future__ import annotations

import copy
import json
from datetime import date, timedelta
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._app import boot_home
from tests.e2e._flow import run_flow
from tests.e2e._geometry import assert_no_horizontal_overflow

_THEME_KEY = "home-automation.theme"  # term-app-exempt: this app's fixed identifier
_EXPECTED_BG = {"light": "rgb(255, 255, 255)", "dark": "rgb(13, 17, 23)"}
_LEGS = [(390, "light"), (390, "dark"), (1280, "light"), (1280, "dark")]


def _chart_data(page: Page, canvas_id: str) -> List[List[float]]:
    return page.evaluate(
        "(id) => Chart.getChart(document.getElementById(id)).data.datasets.map((d) => d.data)",
        canvas_id,
    )


def _open_history(page: Page, base_url: str) -> None:
    boot_home(page, base_url)
    page.locator("#tabIot").click()
    page.wait_for_selector("#paneIot", state="visible")
    page.locator("#teslaHistoryOpen").click()
    expect(page.get_by_test_id("tesla-history-sheet")).to_be_visible()


def _set_up_car(mock_api: Callable, sample_units: List[Dict], mock_energy: Callable,
                mock_tesla: Callable, sample_tesla: Dict) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_tesla(sample_tesla)


def _history_sheet_shows_figures_charts_and_sessions(
    leg, page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    width, theme = leg
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    page.set_viewport_size({"width": width, "height": 900})
    page.add_init_script(f"localStorage.setItem({json.dumps(_THEME_KEY)}, {json.dumps(theme)})")
    _open_history(page, base_url)

    assert page.evaluate("document.documentElement.dataset.theme") == theme
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == _EXPECTED_BG[theme]

    body = page.locator("#teslaHistoryBody")
    expect(body).to_have_attribute("data-state", "ready")
    expect(page.locator("#teslaStatKm")).to_have_text("214 km")
    expect(page.locator("#teslaStatCharged")).to_have_text("38.4 kWh")
    expect(page.locator("#teslaStatEff")).to_have_text("16.0 kWh/100 km")
    expect(page.locator("#teslaStatsCaption")).to_have_text(
        "This week so far · 6 drives · 2 charging sessions · 30.2 kWh at home"
    )

    # Twelve weekly bars ending this week; the stubbed three sit at the end.
    page.wait_for_function("() => window.Chart && Chart.getChart(document.getElementById('teslaChargeChart'))")
    [km] = _chart_data(page, "teslaKmChart")
    assert len(km) == 12
    assert km[-3:] == [120.0, 310.5, 214.0] and not any(km[:-3])
    home, away = _chart_data(page, "teslaChargeChart")
    assert home[-2:] == [40.1, 30.2]
    assert [round(v, 1) for v in away[-2:]] == [12.2, 8.2]

    charges = page.get_by_test_id("tesla-charge-list").locator(".action-row-title")
    expect(charges).to_have_text(["9.1 kWh · Home", "29.3 kWh · Away"])
    expect(page.get_by_test_id("tesla-drive-list").locator(".action-row-title")).to_have_text(
        ["About Home to near Exampleton"])
    expect(page.get_by_test_id("tesla-drive-list").locator(".action-row-meta")).to_contain_text(
        "25.0 km · ~6.0 kWh · 80 to 70 %")
    assert_no_horizontal_overflow(page)

    page.locator("#teslaHistoryPeriod [data-period=day]").click()
    expect(page.locator("#teslaStatKm")).to_have_text("31 km")
    expect(page.locator("#teslaDayLabel")).to_have_text("Today")
    expect(page.locator("#teslaHistoryCharts")).to_be_hidden()
    routes = page.get_by_test_id("tesla-drive-list").locator(".action-row-title")
    expect(routes).to_have_text(["Home to the office", "About Sampleford-upon-Example to unknown"])
    # Both names are read whole: the row wraps instead of cutting the destination.
    assert routes.last.evaluate("(el) => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight + 1")
    assert_no_horizontal_overflow(page)


@pytest.mark.chromium_only
def _month_toggle_reads_the_monthly_figures(
    page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    _open_history(page, base_url)
    expect(page.locator("#teslaHistoryBody")).to_have_attribute("data-state", "ready")

    with page.expect_request("**/api/tesla/history?period=month"):
        page.locator("#teslaHistoryPeriod [data-period=month]").click()
    expect(page.locator("#teslaHistoryPeriod [data-period=month]")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#teslaStatsCaption")).to_contain_text("This month so far")
    page.wait_for_function(
        "() => window.Chart && Chart.getChart(document.getElementById('teslaKmChart'))?.data.labels.length === 12"
    )


@pytest.mark.chromium_only
def _day_picker_steps_back_and_an_empty_day_says_so(
    page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    _open_history(page, base_url)
    expect(page.locator("#teslaDayPicker")).to_be_hidden()
    page.locator("#teslaHistoryPeriod [data-period=day]").click()
    expect(page.locator("#teslaStatsCaption")).to_have_text(
        "Today so far · 2 drives · 1 charging session · 9.1 kWh at home")
    expect(page.locator("#teslaDayNext")).to_be_disabled()

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    with page.expect_request(f"**/api/tesla/history?period=day&date={yesterday}"):
        page.locator("#teslaDayPrev").click()
    body = page.locator("#teslaHistoryBody")
    expect(body).to_have_attribute("data-state", "empty")
    expect(body.locator(".empty-state-message")).to_have_text("No drives or charging this day")

    page.locator("#teslaDayNext").click()
    expect(body).to_have_attribute("data-state", "ready")
    expect(page.locator("#teslaDayLabel")).to_have_text("Today")

    page.locator("#teslaHistoryPeriod [data-period=week]").click()
    expect(page.locator("#teslaDayPicker")).to_be_hidden()
    expect(page.locator("#teslaHistoryCharts")).to_be_visible()


def _a_drive_row_opens_its_route(
    page: Page, base_url: str, mock_tesla_history: Callable,
    sample_tesla_history: Callable, sample_tesla_sessions: Dict,
) -> None:
    mock_tesla_history(sample_tesla_history, sample_tesla_sessions)
    page.set_viewport_size({"width": 390, "height": 844})
    _open_history(page, base_url)
    page.locator("#teslaHistoryPeriod [data-period=day]").click()
    drives = page.get_by_test_id("tesla-drive-list")
    expect(drives.locator(".action-row-meta").first).to_contain_text(
        "1 stop · top 92 km/h · avg 41 km/h · by Person A and Person B")
    # Only a drive with a recorded route is a button.
    expect(drives.locator("button.action-row-main")).to_have_count(1)

    drives.locator("button.action-row-main").click()
    route_sheet = page.get_by_test_id("tesla-route-sheet")
    expect(route_sheet).to_be_visible()
    expect(page.locator("#teslaRouteBody")).to_have_attribute("data-state", "ready")
    expect(page.locator("#teslaRouteTitle")).to_have_text("Home to the office")
    expect(page.locator("#teslaRouteTop")).to_have_text("92 km/h")
    expect(page.locator("#teslaRouteAvg")).to_have_text("41 km/h")
    expect(page.locator("#teslaRouteStopCount")).to_have_text("1")
    # Both phones aboard are drawn, each with its own dash; the car and the phone elsewhere are not.
    lines = page.get_by_test_id("tesla-route-map").locator("polyline")
    expect(lines).to_have_count(2)
    assert lines.evaluate_all("(ls) => ls.map((l) => l.getAttribute('stroke-dasharray') || '')") == ["", "7 5"]
    expect(page.locator("#teslaRouteLegend li")).to_have_text(["Person A", "Person B"])
    expect(page.locator("#teslaRouteOthers")).to_have_text("Also sent points, not in the car: Person C")
    expect(page.get_by_test_id("tesla-route-stops").locator(".action-row-title")).to_have_text(["Exampleton"])
    assert_no_horizontal_overflow(page)

    page.locator("#teslaRouteDone").click()
    expect(route_sheet).to_be_hidden()
    expect(page.get_by_test_id("tesla-history-sheet")).to_be_visible()


@pytest.mark.chromium_only
def _history_empty_state_while_collection_is_off(
    page: Page, base_url: str, mock_tesla_history: Callable,
) -> None:
    def _empty(period: str) -> Dict:
        return {"configured": True, "sampler_enabled": False, "period": period, "buckets": []}

    mock_tesla_history(_empty, {"configured": True, "drives": [], "charging": []})
    _open_history(page, base_url)

    body = page.locator("#teslaHistoryBody")
    expect(body).to_have_attribute("data-state", "empty")
    expect(body.locator(".empty-state-message")).to_have_text("Car data collection is off")
    expect(page.locator("#teslaHistoryData")).to_be_hidden()


@pytest.mark.chromium_only
def _history_error_offers_retry(page: Page, base_url: str) -> None:
    page.route("**/api/tesla/history*", lambda route: route.fulfill(status=503, body='{"detail":"down"}'))
    _open_history(page, base_url)

    body = page.locator("#teslaHistoryBody")
    expect(body).to_have_attribute("data-state", "error")
    expect(body.locator(".empty-state-action")).to_have_text("Retry")


def test_tesla_history(
    page: Page, base_url: str, request: pytest.FixtureRequest,
    mock_api: Callable, sample_units: List[Dict], mock_energy: Callable,
    mock_tesla: Callable, sample_tesla: Dict,
) -> None:
    """Car history sheet: figures, charts and sessions at phone and desktop widths in both themes, month toggle, day picker, a drive's route, empty state, error retry."""
    run_flow(
        request, page, base_url,
        (_history_sheet_shows_figures_charts_and_sessions, {'leg': (390, 'light')}),
        (_history_sheet_shows_figures_charts_and_sessions, {'leg': (390, 'dark')}),
        (_history_sheet_shows_figures_charts_and_sessions, {'leg': (1280, 'light')}),
        (_history_sheet_shows_figures_charts_and_sessions, {'leg': (1280, 'dark')}),
        _month_toggle_reads_the_monthly_figures,
        _day_picker_steps_back_and_an_empty_day_says_so,
        _a_drive_row_opens_its_route,
        _history_empty_state_while_collection_is_off,
        _history_error_offers_retry,
        per_step=lambda: _set_up_car(
            mock_api, copy.deepcopy(sample_units), mock_energy, mock_tesla, copy.deepcopy(sample_tesla),
        ),
    )

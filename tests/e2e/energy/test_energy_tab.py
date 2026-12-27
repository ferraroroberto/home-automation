"""Energy tab — the glance card, Today, History, and the solar diagnostics.

Flow/chart render (the #883 shared-system layout), the pane's loading/unavailable/stale states, the chart
tick budget and non-colour series cues, the feed-outage note (#579) and the
sun-position overlay (#590).
"""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, expect

from tests.e2e._app import boot_home, hold_reads, open_settings, open_settings_sheet
from tests.e2e._flow import run_flow
from tests.e2e._geometry import (
    assert_no_horizontal_overflow,
    chart_dataset_cues,
    chart_tick_budget,
)
from tests.e2e._surface import surface
from tests.e2e.fixtures.solar_savings import (
    solar_savings_body,
    solar_savings_settings_body,
)

# A 503's raw backend detail. The UI shows its own copy ("live data
# unavailable") and must never surface this text (#778: the leak checks had
# asserted on an IP the detail stopped carrying when SMA became FusionSolar,
# so they could not fail).
_RAW_503_DETAIL = "FusionSolar portal timed out after 10 seconds"
_RAW_503_BODY = '{"detail":"%s"}' % _RAW_503_DETAIL


def _set_history(page: Page, *, period: str | None = None, view: str | None = None) -> None:
    """Change the History chart through its Filters & sort sheet, then close it."""
    page.locator("#historyFiltersOpen").click()
    expect(page.locator("#energyHistoryFiltersSheet")).to_be_visible()
    if period is not None:
        page.locator("#historyRange").select_option(period)
    if view is not None:
        page.locator(f'#historyView [data-view="{view}"]').click()
    page.locator("#energyHistoryFiltersDone").click()
    expect(page.locator("#energyHistoryFiltersSheet")).to_be_hidden()


def _history_filters_sheet_is_the_one_control_row_and_counts_what_is_active(page: Page) -> None:
    """The period and the Energy / Money switch live in one sheet; the trigger counts what differs from the defaults."""
    trigger = page.locator("#historyFiltersOpen")
    badge = page.locator("#historyFiltersBadge")
    # No second control row on the card: neither control is outside the sheet.
    expect(page.locator(".energy-history-body #historyRange")).to_have_count(0)
    expect(page.locator(".energy-history-body #historyView")).to_have_count(0)
    expect(badge).to_be_hidden()
    expect(trigger).to_have_attribute("aria-label", "Filters & sort")
    # The glyph is in the inline sprite (a missing symbol draws nothing).
    expect(page.locator("#i-sliders-horizontal")).to_have_count(1)
    expect(page.locator("#historyMeta")).to_have_text("Day · Energy")

    _set_history(page, period="week")
    expect(badge).to_have_text("1")
    expect(trigger).to_have_attribute("aria-label", "Filters & sort, 1 active: period Week")
    expect(page.locator("#historyMeta")).to_have_text("Week · Energy")

    _set_history(page, view="money")
    expect(badge).to_have_text("2")
    expect(trigger).to_have_attribute(
        "aria-label", "Filters & sort, 2 active: period Week, showing money"
    )

    # The sheet fits a short phone with its footer reachable, and Clear resets.
    page.set_viewport_size({"width": 390, "height": 664})
    trigger.click()
    sheet = page.locator("#energyHistoryFiltersSheet")
    expect(sheet).to_be_visible()
    box = sheet.bounding_box()
    assert box is not None and box["y"] >= 0 and box["y"] + box["height"] <= 664, box
    expect(page.locator("#energyHistoryFiltersDone")).to_be_in_viewport()
    surface(page, "energy.history-filters-sheet")
    page.locator("#energyHistoryFiltersClear").click()
    expect(badge).to_be_hidden()
    expect(page.locator("#historyMeta")).to_have_text("Day · Energy")
    expect(page.locator("#aggChart")).to_be_visible()
    page.locator("#energyHistoryFiltersDone").click()
    page.set_viewport_size({"width": 390, "height": 844})


def _energy_tab_renders_flow_and_charts(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()  # default fixture: PV 2500 W, house 1300 W, export 1200 W
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()

    # Glance card (#883): the flow row, with thousands separators.
    expect(page.locator("#flowPv")).to_have_text("2,500 W")
    expect(page.locator("#flowHouse")).to_have_text("1,300 W")
    expect(page.locator("#flowGrid")).to_have_text("1,200 W")
    # Exporting (surplus > 0) → the grid arrow points out and reads as export.
    # A Lucide glyph, not a ▶ character standing in for an icon (#779), and the
    # Grid node names the direction in words, so it never rests on the arrow.
    grid_arrow = page.locator("#wireGrid")
    expect(grid_arrow).to_have_class("flow-arrow is-export")
    expect(grid_arrow.locator("svg.icon use")).to_have_attribute("href", "#i-arrow-right")
    expect(grid_arrow).to_have_text("")
    expect(page.locator("#flowGridName")).to_have_text("Exporting")
    # …then one line: self-sufficiency and self-consumption right now.
    expect(page.locator(".energy-glance-line")).to_have_text(
        "100% self-sufficient now · 52% of solar used here"
    )

    # Today card, from /api/energy/today: two meters and the day's savings.
    expect(page.locator("#genTotal")).to_have_text("9.00 kWh")
    expect(page.locator("#genBar").locator("..")).to_have_attribute("aria-valuenow", "61")
    # Savings €: the tiered avoided-cost from /api/energy/cost?range=day
    # (the cost fixture's totals.savings), not a flat-rate computation.
    expect(page.locator("#savEur")).to_have_text("€0.37")
    expect(page.locator("#savExport")).to_have_text("€0.00")

    # History (decision 9 of #872): one card, Day + Energy by default.
    expect(page.locator("#aggChart")).to_be_visible()
    expect(page.locator("#liveChart")).to_be_hidden()
    expect(page.locator("#exportCreditChart")).to_be_hidden()
    expect(page.locator("#energySummary")).to_contain_text("Solar consumed")
    # Chart.js loads on the first Energy visit (#760), so wait for the charts.
    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#exportCreditChart'))"
    )
    assert page.locator("#aggChart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets.map(dataset => dataset.label)"
    ) == ["Production", "Consumption", "Grid imported", "Solar consumed", "Solar exported"]
    assert page.locator("#exportCreditChart").evaluate(
        "canvas => Chart.getChart(canvas).data.datasets.map(dataset => dataset.label)"
    ) == ["Grid cost", "Avoided cost", "Export income"]
    surface(page, "energy.overview")
    _history_filters_sheet_is_the_one_control_row_and_counts_what_is_active(page)

    # Money: the same period, the tariff estimate, a row per tariff period.
    _set_history(page, view="money")
    expect(page.locator("#exportCreditChart")).to_be_visible()
    expect(page.locator("#aggChart")).to_be_hidden()
    expect(page.locator("#costSummary")).to_contain_text("Bill estimate")
    expect(page.locator("#costPeriods .action-row")).to_have_count(3)
    expect(page.locator("#costPeriods .action-row").first).to_contain_text("Off-peak")
    _money_view_shows_the_billing_period(page)
    # Live has no money view, so it is unavailable while Money shows.
    page.locator("#historyFiltersOpen").click()
    expect(page.locator('#historyRange option[value="live"]')).to_be_disabled()
    page.locator("#energyHistoryFiltersDone").click()

    _all_figures_sheet_lists_the_bill_and_periods(page)

    # Live: the last hour of the flow; Money is unavailable while it shows.
    _set_history(page, view="energy")
    _set_history(page, period="live")
    expect(page.locator("#liveChart")).to_be_visible()
    page.locator("#historyFiltersOpen").click()
    expect(page.locator('#historyView [data-view="money"]')).to_be_disabled()
    page.locator("#historyRange").select_option("day")
    expect(page.locator('#historyView [data-view="money"]')).to_be_enabled()
    page.locator("#energyHistoryFiltersDone").click()

    _edit_export_rates_from_money_view(page)


def _all_figures_sheet_lists_the_bill_and_periods(page: Page) -> None:
    """All figures: the totals, the bill's invoice-order lines, then each period and their total."""
    page.locator("#energyFiguresOpen").click()
    sheet = page.locator("#energyFiguresSheet")
    expect(sheet).to_be_visible()
    expect(sheet).to_have_attribute("data-save-model", "instant")
    expect(sheet).to_contain_text("Total solar benefit")
    expect(sheet.locator(".energy-figures-head")).to_have_count(5)
    expect(sheet.locator(".energy-figures-head").first).to_have_text("Bill")
    expect(sheet).to_contain_text("Electricity tax")
    expect(sheet.locator(".energy-figures-head").last).to_have_text("Total")
    surface(page, "energy.energy-figures-sheet")
    page.locator("#energyFiguresSheetDone").click()
    expect(sheet).to_be_hidden()


def _money_view_shows_the_billing_period(page: Page) -> None:
    """The running bill with its cap use, the last bill against its invoice,
    and the invoice the prices come from, flagged stale."""
    expect(page.locator("#costSummary")).to_contain_text("55% of cap")
    expect(page.locator("#billPeriods .bill-current")).to_contain_text("€43.10")
    expect(page.locator("#billPeriods .bill-current")).to_contain_text("80% of discount cap")
    expect(page.locator("#billPeriods .bill-last")).to_contain_text("Invoice €40.00")
    expect(page.locator("#billPeriods .bill-prices")).to_contain_text("2 Mar–1 Apr")
    expect(page.locator("#billPeriods .bill-prices-stale")).to_have_text("Stale")


def _edit_export_rates_from_money_view(page: Page) -> None:
    """Add, edit and delete an export rate through Money's Export rate row."""
    # Export compensation moved to Settings (#883); Money's Export rate row
    # shows the current rate and opens its sheet there (#886).
    _set_history(page, view="money")
    expect(page.locator("#exportRateRowMeta")).to_have_text("€0.05000 / kWh")
    page.locator("#exportRateOpen").click()
    expect(page.locator("#paneSettings")).to_be_visible()
    expect(page.locator("#exportRateSheet")).to_be_visible()
    expect(page.locator("#exportRateCurrent")).to_have_text("€0.05000 / kWh")
    surface(page, "energy.export-rate-sheet")
    # One primary per sheet: the footer's Done. Add rate is the form's own tint action.
    expect(page.locator("#exportRateSheet .button-primary")).to_have_count(1)
    expect(page.locator("#exportRateSheet .detail-actions .button-primary")).to_have_count(1)
    expect(page.locator("#exportRateAdd")).to_have_class(re.compile(r"\bbutton-tint\b"))
    page.locator("#exportRateDate").fill("2026-09-05")
    page.locator("#exportRateAdd").click()
    expect(page.locator("#exportRateError")).to_have_text("Enter an export rate.")
    expect(page.locator("#exportRateValue")).to_be_focused()
    expect(page.locator("#exportRateList")).not_to_contain_text("2026-09-05")

    page.locator("#exportRateValue").fill("0.16774")
    page.locator("#exportRateAdd").click()
    expect(page.locator("#exportRateList")).to_contain_text("2026-09-05")
    expect(page.locator("#exportRateCurrent")).to_have_text("€0.16774 / kWh")

    # The list sits flush with the sheet's own text, not 14 px in (#954).
    note = page.locator("#exportRateSheet .settings-sheet-note").bounding_box()
    title = page.locator("#exportRateList .action-row-title").first.bounding_box()
    assert abs(title["x"] - note["x"]) <= 1, (title["x"], note["x"])

    page.locator("[data-rate-date='2026-09-05'] .action-row-main").click()
    expect(page.locator("#exportRateAdd")).to_have_text("Save changes")
    page.locator("#exportRateValue").fill("0.18000")
    page.locator("#exportRateAdd").click()
    expect(page.locator("#exportRateList")).to_contain_text("€0.18000 / kWh")

    page.locator("[data-rate-date='2026-09-05'] .action-row-main").click()
    page.locator("#exportRateDelete").click()
    expect(page.locator("#confirmDialog")).to_be_visible()
    page.locator("#confirmOk").click()
    expect(page.locator("#exportRateList")).not_to_contain_text("2026-09-05")


def _energy_tab_shows_contextual_unavailable_state(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_security: Callable,
) -> None:
    mock_api(sample_units)
    # The Home pane also reads /api/security on boot. Unstubbed it reaches the
    # real RISCO cloud (a toast of its own when the instance has no credentials,
    # as on a clean runner), and that toast would replace the energy one below.
    mock_security()
    page.route(
        "**/api/energy",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body=_RAW_503_BODY,
        ),
    )
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()

    expect(page.locator("#paneEnergy")).to_have_attribute("data-state", "error")
    expect(page.locator("#energyFeedback .empty-state-message")).to_have_text(
        "Live energy unavailable"
    )
    expect(page.locator("#toast")).to_contain_text("Couldn't load live energy")
    expect(page.locator("#toast")).not_to_contain_text(_RAW_503_DETAIL)
    expect(page.locator("#energyFeedback")).not_to_contain_text(_RAW_503_DETAIL)
    surface(page, "energy.unavailable")


def _energy_tab_loads_then_keeps_and_labels_last_good_flow_on_poll_failure(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    release = hold_reads(page, "/api/energy")
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()

    expect(page.locator("#paneEnergy")).to_have_attribute("data-state", "loading")
    expect(page.locator("#energyFeedback .empty-state-message")).to_have_text(
        "Reading live energy…"
    )
    surface(page, "energy.loading")
    release()
    expect(page.locator("#paneEnergy")).to_have_attribute("data-state", "ready")
    expect(page.locator("#energyFeedback")).to_be_hidden()
    expect(page.locator("#flowPv")).to_have_text("2,500 W")

    page.route(
        "**/api/energy",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body=_RAW_503_BODY,
        ),
    )
    page.locator("#tabAc").click()
    page.locator("#tabEnergy").click()

    expect(page.locator("#paneEnergy")).to_have_attribute("data-state", "stale")
    expect(page.locator("#flowPv")).to_have_text("2,500 W")
    expect(page.locator("#energyFeedback")).to_contain_text("Last updated")
    expect(page.locator("#energyFeedback")).to_contain_text("live data unavailable")
    expect(page.locator("#energyFeedback")).not_to_contain_text(_RAW_503_DETAIL)
    expect(page.locator("#toast")).to_contain_text("Couldn't load live energy")
    expect(page.locator("#toast")).not_to_contain_text(_RAW_503_DETAIL)
    surface(page, "energy.stale")


def _energy_chart_tick_budget_updates_with_viewport(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    samples = [
        {
            "ts": 1_700_000_000 + index * 300,
            "pv_power_w": 2_000.0 + index * 10,
            "house_consumption_w": 1_200.0,
            "grid_import_w": 0.0,
            "grid_export_w": 800.0 + index * 10,
            "pv_surplus_w": 800.0 + index * 10,
            "inverter_reachable": True,
            "meter_reachable": True,
        }
        for index in range(24)
    ]
    buckets = [
        {
            "key": f"2026-06-19T{index:02d}",
            "label": f"{index:02d}:00",
            "pv_wh": 1_800.0,
            "house_wh": 1_100.0,
            "import_wh": 0.0,
            "export_wh": 700.0,
            "pv_n": 60,
            "pv_missing": False,
        }
        for index in range(24)
    ]
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy(samples=samples, buckets=buckets)
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()
    # The live chart sits behind History › Live (#883).
    _set_history(page, period="live")

    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#liveChart'))?.data.labels.length >= 24"
    )
    assert chart_tick_budget(page, "#liveChart").max_ticks_limit == 4

    page.set_viewport_size({"width": 772, "height": 844})
    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#liveChart'))"
        ".options.scales.x.ticks.maxTicksLimit === 8"
    )


def _energy_series_have_non_colour_visual_cues(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()
    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#liveChart'))?.data.datasets.length === 3"
    )

    cues = chart_dataset_cues(page, "#liveChart")
    assert [(c.label, c.border_dash, c.point_style) for c in cues] == [
        ("Generation", [], "circle"),
        ("Grid-supplied", [8, 4], "rectRot"),
        ("Consumption", [2, 4], "triangle"),
    ]


def _a_feed_outage_is_visible_as_an_outage_not_a_collapse(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """#579: the day the PV feed died must not read as the day the array died.

    The whole point of the issue is that this distinction is *visible*, so it
    is asserted where a user would see it — the note under today's generation,
    the forecast card's meta line, and the forecast overlay drawing the
    under-covered hours as hollow, dashed projections rather than solid points.
    """
    actual = [
        {"hour": h, "wh": 900.0, "measured_wh": 900.0,
         "estimated": False, "partial": False, "coverage": 0.98}
        for h in range(24)
    ]
    # 09:00 measured only a quarter of its hour; 10:00 half of it.
    actual[9] = {"hour": 9, "wh": 3400.0, "measured_wh": 850.0,
                 "estimated": True, "partial": False, "coverage": 0.25}
    actual[10] = {"hour": 10, "wh": 4600.0, "measured_wh": 2300.0,
                  "estimated": True, "partial": False, "coverage": 0.5}

    mock_api(sample_units)
    mock_energy(
        forecast={"actual": actual, "actual_gap_hours": 1.25},
        today_gap_hours=1.25,
    )
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()

    gap = page.locator("#genGap")
    expect(gap).to_be_visible()
    expect(gap).to_contain_text("1.3 h")
    expect(page.locator("#forecastMeta")).to_contain_text("feed offline")

    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#forecastChart'))"
        "?.data.datasets[1].data.filter(v => v != null).length === 24"
    )
    marks = page.evaluate(
        "() => {"
        "  const ds = Chart.getChart(document.querySelector('#forecastChart'))"
        "    .data.datasets[1];"
        "  return {"
        "    marked: ds.pointRadius.map((r, i) => r > 0 ? i : -1).filter(i => i >= 0),"
        "    hollow: ds.pointBackgroundColor,"
        "    dashedAtGap: String(ds.segment.borderDash({ p1DataIndex: 9 })),"
        "    dashedAtGood: String(ds.segment.borderDash({ p1DataIndex: 13 })),"
        "  };"
        "}"
    )
    assert marks["marked"] == [9, 10]        # only the under-covered hours
    assert marks["hollow"] == "transparent"  # …drawn as projections
    assert marks["dashedAtGap"] == "4,3"
    assert marks["dashedAtGood"] == "undefined"


def _sun_position_diagnostic_plots_measured_pr_and_names_what_it_dropped(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """#590: the divergence is readable as geometry, and gaps are never plotted.

    Asserted where a user would see it: the card is folded away and costs
    nothing until opened, the measured points land at their sun azimuths beside
    the flat modelled reference, and the hours the feed only partly reached are
    named in the note rather than quietly drawn as a low performance ratio.
    """
    points = [
        {"hour": 11, "azimuth_deg": 165.0, "elevation_deg": 62.0,
         "effective_pr": 0.785, "actual_wh": 3140.0, "expected_wh": 3200.0,
         "gti_w_m2": 800.0, "coverage": 0.98},
        {"hour": 15, "azimuth_deg": 245.0, "elevation_deg": 41.0,
         "effective_pr": 0.551, "actual_wh": 1500.0, "expected_wh": 2180.0,
         "gti_w_m2": 545.0, "coverage": 0.98},
        {"hour": 17, "azimuth_deg": 285.0, "elevation_deg": 22.0,
         "effective_pr": 0.178, "actual_wh": 260.0, "expected_wh": 1170.0,
         "gti_w_m2": 292.0, "coverage": 0.98},
    ]
    mock_api(sample_units)
    mock_energy(sun_overlay={
        "points": points,
        "excluded": [{"hour": 9, "reason": "coverage"},
                     {"hour": 10, "reason": "coverage"},
                     {"hour": 19, "reason": "no_data"}],
        "excluded_coverage": 2,
        "excluded_no_data": 1,
        "modelled_pr": 0.8,
    })
    boot_home(page, base_url)
    open_settings(page)  # the diagnostic moved off the Energy tab in #779

    # A row in Settings › Energy (#886) — nothing is fetched or drawn until
    # its sheet opens.
    expect(page.locator("#sunOverlaySheet")).to_be_hidden()
    assert page.evaluate(
        "() => !window.Chart?.getChart(document.querySelector('#sunOverlayChart'))"
    )

    page.locator('#paneSettings [data-settings-sheet="sunOverlaySheet"]').click()
    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#sunOverlayChart'))"
        "?.data.datasets[0].data.length === 3"
    )

    plotted = page.evaluate(
        "() => {"
        "  const c = Chart.getChart(document.querySelector('#sunOverlayChart'));"
        "  return {"
        "    measured: c.data.datasets[0].data.map(p => [p.x, p.y]),"
        "    modelled: c.data.datasets[1].data.map(p => [p.x, p.y]),"
        "  };"
        "}"
    )
    # The measured points sit at their own sun azimuths, falling away as the sun
    # moves west — the signature the card exists to make self-service.
    assert plotted["measured"] == [[165, 0.785], [245, 0.551], [285, 0.178]]
    # …against one flat modelled reference spanning the plotted azimuths.
    assert plotted["modelled"] == [[165, 0.8], [285, 0.8]]

    # The dropped hours are named, not silently absent — and the two kinds are
    # told apart, because a partly-covered hour and a never-measured one mean
    # different things to whoever is reading the day.
    note = page.locator("#sunOverlayNote")
    expect(note).to_contain_text("3 hours plotted")
    expect(note).to_contain_text("2 hours excluded — feed coverage too short")
    expect(note).to_contain_text("1 daylight hour never measured")
    expect(page.locator("#sunOverlayEmpty")).to_be_hidden()
    surface(page, "energy.sun-overlay-sheet")


def _sun_position_diagnostic_empty_day_is_an_empty_state_not_an_error(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """A day the app was not running for has no rollups — that is not an error."""
    mock_api(sample_units)
    mock_energy(sun_overlay={"points": [], "excluded": [], "excluded_coverage": 0})
    boot_home(page, base_url)
    open_settings_sheet(page, "sunOverlaySheet")

    empty = page.locator("#sunOverlayEmpty")
    expect(empty).to_be_visible()
    expect(empty).to_contain_text("No measured hours")
    expect(page.locator("#sunOverlayNote")).to_contain_text("0 hours plotted")
    surface(page, "energy.sun-overlay-empty")


def _seasonal_ceiling_reads_today_against_june_and_counts_left_out_days(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """#1366: today's clear-sky ceiling against June, and measured days as shares.

    The figures come from the stub; asserted is what a person reads: the
    headline, the meter's share, yesterday's share, the line counting left-out
    days, and a year chart whose measured bars skip the left-out day.
    """
    mock_api(sample_units)
    mock_energy()
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()

    expect(page.locator("#ceilingHeadline")).to_have_text("A perfect day today gives at most 14.2 kWh")
    expect(page.locator("#ceilingVsLabel")).to_have_text("vs June")
    expect(page.locator("#ceilingPct")).to_have_text("39%")
    expect(page.locator("#ceilingPeakSub")).to_have_text("of 7.9 kWp")
    expect(page.locator("#ceilingNote")).to_contain_text("Left out: 1 day with incomplete readings.")
    page.wait_for_function(
        "() => window.Chart?.getChart(document.querySelector('#ceilingChart'))"
        "?.data.datasets[0].data.length === 365"
    )
    drawn = page.evaluate(
        "() => Chart.getChart(document.querySelector('#ceilingChart'))"
        ".data.datasets[1].data.filter(v => v != null).length"
    )
    assert drawn == 29  # 30 measured days, one left out as incomplete


def _solar_savings_shows_both_cases_and_its_inputs(page: Page, base_url: str) -> None:
    """Money's Solar savings rows: the shared card in both tax-break cases, and the inputs sheet."""
    def _answer(route) -> None:
        body = solar_savings_body(expected="expected=true" in route.request.url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/energy/solar-savings*", _answer)
    page.route("**/api/settings/solar-savings", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(solar_savings_settings_body())))
    page.set_viewport_size({"width": 390, "height": 844})
    boot_home(page, base_url)
    page.locator("#tabEnergy").click()
    _set_history(page, view="money")

    page.locator("#solarSavingsOpen").click()
    expect(page.locator("#solarSavingsBody")).to_have_attribute("data-state", "ready")
    expect(page.locator("#solarStatSaved")).to_have_text("€220")
    expect(page.locator("#solarSavingsCaption")).to_contain_text("12 panels · Since")
    expect(page.locator("#solarSavingsCaption")).to_contain_text("€12,000 paid up front")
    expect(page.get_by_test_id("solar-savings-gaps")).to_contain_text(
        "Not known yet: permit fee, income-tax deduction status.")
    expect(page.get_by_test_id("solar-savings-gaps")).to_contain_text(
        "Requested, not confirmed and not counted: the property-tax bonus.")
    rows = page.get_by_test_id("solar-savings-table").locator("tbody tr")
    expect(rows.nth(1)).to_have_text("Heating€0€100€100")
    page.wait_for_function("() => window.Chart && Chart.getChart(document.getElementById('solarSavingsChart'))")
    labels = page.evaluate("Chart.getChart(document.getElementById('solarSavingsChart')).data.datasets"
                           ".map((d) => d.label)")
    assert labels[1] == "With solar heating"
    assert_no_horizontal_overflow(page)
    surface(page, "energy.solar-savings-sheet")

    page.locator('#solarSavingsCase [data-expected="true"]').click()
    expect(page.locator("#solarSavingsCaption")).to_contain_text("Expected, not confirmed")
    expect(page.locator("#solarStatBreaks")).to_have_text("€1,500")
    page.locator("#solarSavingsDone").click()

    page.locator("#solarSavingsInputsOpen").click()
    expect(page.locator("[data-input=solar_cost_eur]")).to_have_value("8000")
    expect(page.locator("[data-input=property_tax_status]")).to_have_value("requested")
    expect(page.locator("[data-input=income_tax_status]")).to_have_value("")
    assert_no_horizontal_overflow(page)
    surface(page, "energy.solar-savings-inputs-sheet")


def test_energy_tab(
    page: Page, base_url: str, request: pytest.FixtureRequest,
) -> None:
    """Energy tab: flow and charts, unavailable and stale states, tick budget, outage, seasonal ceiling, sun-position diagnostic."""
    run_flow(
        request, page, base_url,
        _energy_tab_renders_flow_and_charts,
        _energy_tab_shows_contextual_unavailable_state,
        _energy_tab_loads_then_keeps_and_labels_last_good_flow_on_poll_failure,
        _energy_chart_tick_budget_updates_with_viewport,
        _energy_series_have_non_colour_visual_cues,
        _a_feed_outage_is_visible_as_an_outage_not_a_collapse,
        _seasonal_ceiling_reads_today_against_june_and_counts_left_out_days,
        _sun_position_diagnostic_plots_measured_pr_and_names_what_it_dropped,
        _sun_position_diagnostic_empty_day_is_an_empty_state_not_an_error,
        _solar_savings_shows_both_cases_and_its_inputs,
    )

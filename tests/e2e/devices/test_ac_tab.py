"""The AC tab: pane states, the row's controls and the unit sheet.

Pane states are the `data-state` machine (loading, true-empty, unavailable,
stale) and the cached-snapshot paint. The row draws a unit on the shared row
(power is its switch); the setpoint and fan live in the unit sheet, which
sends each change as it is made (decision 4 of #872) through POST
/api/units/{id}, the stub echoing the merged snapshot. The sheet's settings
rows open a page of the same sheet, gated on the unit's capabilities.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e._ac_day_plan import (
    day_plan_draws_each_room_and_overlays_a_second_preset,
    day_plan_drops_a_replan_reply_the_draft_has_moved_past,
    day_plan_edits_a_draft_by_dragging_and_saves_it_as_a_new_preset,
)
from tests.e2e._app import boot_ac, boot_home, hide_toast, hold_reads
from tests.e2e._flow import run_flow
from tests.e2e._geometry import (
    apply_matrix_leg,
    assert_no_horizontal_overflow,
    effective_rect,
)
from tests.e2e._surface import surface


@pytest.mark.chromium_only
def _ac_tab_distinguishes_loading_from_true_empty(
    page: Page, base_url: str, mock_energy: Callable,
) -> None:
    mock_energy()
    page.route(
        "**/api/units",
        lambda route: route.fulfill(
            status=200, content_type="application/json", body='{"units": []}',
        ),
    )
    release = hold_reads(page, "/api/units")
    boot_home(page, base_url)
    page.locator("#tabAc").click()

    expect(page.locator("#paneAc")).to_have_attribute("data-state", "loading")
    expect(page.locator("#acFeedback .empty-state-message")).to_have_text(
        "Reading AC units…"
    )
    hide_toast(page)
    surface(page, "ac.loading")
    release()
    expect(page.locator("#paneAc")).to_have_attribute("data-state", "empty")
    expect(page.locator("#acFeedback .empty-state-message")).to_have_text(
        "No AC units configured"
    )
    surface(page, "ac.empty")


@pytest.mark.chromium_only
def _ac_tab_shows_contextual_unavailable_state(
    page: Page, base_url: str, mock_energy: Callable,
) -> None:
    mock_energy()
    page.route(
        "**/api/units",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail":"melcloud.example.internal timed out after 10 seconds"}',
        ),
    )
    boot_home(page, base_url)
    page.locator("#tabAc").click()

    expect(page.locator("#paneAc")).to_have_attribute("data-state", "error")
    expect(page.locator("#acFeedback .empty-state-message")).to_have_text(
        "AC units unavailable"
    )
    expect(page.locator("#toast")).not_to_contain_text("melcloud.example.internal")
    surface(page, "ac.unavailable")


@pytest.mark.chromium_only
def _ac_poll_failure_preserves_units_and_disables_actions(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    boot_home(page, base_url)
    page.locator("#tabAc").click()
    expect(page.locator("#acUnits .ac-row")).to_have_count(len(sample_units))
    surface(page, "ac.units")

    page.unroute("**/api/units")
    page.route(
        "**/api/units",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail":"melcloud.example.internal timed out after 10 seconds"}',
        ),
    )
    page.locator("#tabEnergy").click()
    page.locator("#tabAc").click()

    expect(page.locator("#paneAc")).to_have_attribute("data-state", "stale")
    expect(page.locator("#acFeedback")).to_contain_text("Last updated")
    expect(page.locator("#acFeedback")).to_contain_text("live data unavailable")
    expect(page.locator("#acUnits .ac-row")).to_have_count(len(sample_units))
    expect(page.locator("#acUnits .ac-line-toggle:enabled")).to_have_count(0)
    expect(page.locator("#acSummary .ac-line-toggle:enabled")).to_have_count(0)
    expect(page.locator("#acFeedback")).not_to_contain_text("melcloud.example.internal")
    surface(page, "ac.stale")


@pytest.mark.chromium_only
def _units_snapshot_paints_before_live_refresh(
    page: Page, base_url: str, sample_units: List[Dict], mock_energy: Callable,
) -> None:
    cached_units = copy.deepcopy(sample_units)
    live_units = copy.deepcopy(sample_units)
    cached_units[0]["name"] = "Snapshot Office"
    live_units[0]["name"] = "Live Office"
    snapshot_store = {
        "version": 1,
        "snapshots": {
            "units": {
                "saved_at": "2026-06-24T20:15:00.000Z",
                "body": {"units": cached_units},
            },
        },
    }
    page.add_init_script(
        "localStorage.setItem('home-automation.apiSnapshots.v1', JSON.stringify(%s));"
        % json.dumps(snapshot_store)
    )
    page.route(
        "**/api/units",
        lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"units": live_units}),
        ),
    )
    release = hold_reads(page, "/api/units")
    mock_energy()
    boot_home(page, base_url)

    # #522: no per-card pill — the cached-vs-live swap is communicated once,
    # via the existing pane-level thin stale-note line (renderAcFeedback()).
    expect(page.locator("#acSummary")).to_contain_text("Snapshot Office")
    expect(page.locator("#acFeedback")).to_contain_text("Last saved")

    release()
    expect(page.locator("#acSummary")).to_contain_text("Live Office")
    expect(page.locator("#acSummary")).not_to_contain_text("Snapshot Office")
    expect(page.locator("#acFeedback")).not_to_contain_text("Last saved")


def _row(page: Page, unit_id: str):
    return page.locator(f'#acUnits [data-unit-id="{unit_id}"]')


def _open_sheet(page: Page, base_url: str, unit_id: str) -> None:
    boot_ac(page, base_url)
    _row(page, unit_id).locator(".action-row-main").click()
    expect(page.locator("#detailDialog")).to_be_visible()


def _unit_posts(page: Page, unit_id: str) -> List[Dict]:
    posts: List[Dict] = []
    page.on("request", lambda r: posts.append(r.post_data_json)
            if (r.method == "POST" and r.url.endswith(f"/api/units/{unit_id}")) else None)
    return posts


def _run_out_the_settle_window(page: Page) -> None:
    """Jump the page clock past the setpoint settle timer, so a late write is
    sent now; the round trip after it lets that request be reported."""
    page.clock.run_for(900)
    page.evaluate("() => fetch('/healthz').then((r) => r.status)")


def _power_toggle_posts_and_rerenders(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    boot_ac(page, base_url)
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-2") and r.method == "POST"
    ) as info:
        _row(page, "unit-2").locator(".ac-line-toggle").click()  # starts OFF
    assert info.value.post_data_json == {"power": True}
    # The row re-renders ON from the read-back, its avatar badged as running.
    expect(_row(page, "unit-2").locator(".ac-line-toggle")).to_have_attribute("aria-checked", "true")
    expect(_row(page, "unit-2").locator(".row-avatar")).to_have_attribute("data-badge", "up")


def _setpoint_taps_settle_into_one_post(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """Decision 4 of #872: the setpoint lives in the sheet and is sent as it
    changes; a burst of taps settles into one write, not one per tap."""
    mock_api(sample_units)
    posts = _unit_posts(page, "unit-1")
    _open_sheet(page, base_url, "unit-1")  # set 24.0, step 0.5
    expect(page.locator("#detailSetTemp")).to_have_text("24.0°")
    page.clock.install()
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1") and r.method == "POST"
    ) as info:
        page.locator("#detailTempUp").click()
        page.locator("#detailTempUp").click()
        expect(page.locator("#detailSetTemp")).to_have_text("25.0°")
    assert info.value.post_data_json == {"set_temperature": 25.0}
    # The row follows the read-back, and no second write trails the first.
    expect(_row(page, "unit-1").locator(".action-row-meta")).to_contain_text("25.0")
    _run_out_the_settle_window(page)
    assert posts == [{"set_temperature": 25.0}]


def _closing_the_sheet_sends_a_dialled_setpoint(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_sheet(page, base_url, "unit-1")
    page.locator("#detailTempDown").click()
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1") and r.method == "POST"
    ) as info:
        page.locator("#detailDone").click()
    assert info.value.post_data_json == {"set_temperature": 23.5}
    expect(page.locator("#detailDialog")).to_be_hidden()


def _setpoint_stops_at_the_mode_minimum(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """A unit at its Cool minimum (16) can't be dialled below it."""
    sample_units[0]["set_temperature"] = 16.0
    mock_api(sample_units)
    posts = _unit_posts(page, "unit-1")
    _open_sheet(page, base_url, "unit-1")
    expect(page.locator("#detailTempDown")).to_be_disabled()
    expect(page.locator("#detailTempUp")).to_be_enabled()
    expect(page.locator("#detailSetTemp")).to_have_text("16.0°")
    page.clock.install()
    page.locator("#detailDone").click()
    _run_out_the_settle_window(page)
    assert posts == [], "the floor must not POST a sub-range value"


def _six_fan_speeds_are_a_select_and_post_fan_speed(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_sheet(page, base_url, "unit-1")
    fan = page.locator("#detailFanSelect")
    expect(page.locator("#detailFanSpeed")).to_be_hidden()
    # Numbered speeds read as digits.
    expect(fan.locator("option:checked")).to_have_text("Auto")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1") and r.method == "POST"
    ) as info:
        fan.select_option("Three")
    assert info.value.post_data_json == {"fan_speed": "Three"}
    expect(fan.locator("option:checked")).to_have_text("3")


def _five_fan_speeds_stay_segmented(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    sample_units[0]["fan_speeds"] = ["Auto", "One", "Two", "Three", "Four"]
    mock_api(sample_units)
    _open_sheet(page, base_url, "unit-1")
    expect(page.locator("#detailFanSelect")).to_be_hidden()
    expect(page.locator('#detailFanSpeed [aria-pressed="true"]')).to_have_text("Auto")


def _offline_unit_row_is_marked_and_inert(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """An unreachable unit says so and cannot be commanded (#520).

    The bug this guards: controls that look live but silently no-op because the
    unit lost its cloud connection.
    """
    sample_units[1]["reachable"] = False  # unit-2 (Studio)
    mock_api(sample_units)
    boot_ac(page, base_url)

    offline = _row(page, "unit-2")
    expect(offline.locator(".row-avatar")).to_have_attribute("data-badge", "down")
    expect(offline.locator(".ac-line-offline")).to_have_text("Offline")
    expect(offline.locator(".ac-line-toggle")).to_be_disabled()
    # The last-known reading stays on screen.
    expect(offline.locator(".action-row-meta")).to_contain_text("Last read 19.0")

    # A reachable sibling is untouched.
    online = _row(page, "unit-1")
    expect(online.locator(".ac-line-offline")).to_have_count(0)
    expect(online.locator(".ac-line-toggle")).to_be_enabled()
    surface(page, "ac.offline")


def _offline_unit_row_marked_on_home_summary(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable,
) -> None:
    """The Home rows mirror the AC tab's offline state (#520)."""
    sample_units[1]["reachable"] = False  # unit-2 (Studio)
    mock_api(sample_units)
    mock_energy()
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector("#acSummary .ac-row", state="visible")

    row = page.locator("#acSummary .ac-row", has_text="Studio")
    # The shared row (#880): the avatar's badge says it should be connected
    # and is not, and the meta line closes on the Offline chip.
    expect(row.locator(".row-avatar")).to_have_attribute("data-badge", "down")
    expect(row.locator(".ac-line-offline")).to_have_text("Offline")
    expect(row.locator(".ac-line-toggle")).to_be_disabled()
    # Only the offline unit is marked.
    expect(page.locator("#acSummary .ac-line-offline")).to_have_count(1)
    expect(page.locator("#acSummary .ac-line-toggle:enabled")).to_have_count(
        len(sample_units) - 1
    )


@pytest.mark.chromium_only
def _row_meta_carries_the_rule_and_the_boost_chip(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """The rule's room target joins the meta line while it steers; a running
    solar boost is an accent chip with its signed offset (#554, #575)."""
    sample_units[0]["temperature_rule"] = {
        "enabled": True, "active_target": 23.0, "boost_active": False, "boost_delta_c": None,
    }
    sample_units[2]["temperature_rule"] = {
        "enabled": True, "active_target": 22.0, "boost_active": True, "boost_delta_c": -2.0,
    }
    mock_api(sample_units)
    boot_ac(page, base_url)
    expect(_row(page, "unit-1").locator(".action-row-meta")).to_contain_text("rule 23.0°")
    expect(_row(page, "unit-1").locator(".ac-line-boost")).to_have_count(0)
    boost = _row(page, "unit-3").locator(".ac-line-boost")
    expect(boost).to_have_text("Boost -2")
    expect(boost).to_have_attribute("data-tone", "accent")


def _overridden_unit_shows_the_dot_and_line_until_resumed(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """A unit changed by hand is marked on its row and in its sheet; Resume ends it."""
    page.set_viewport_size({"width": 390, "height": 844})
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
    sample_units[0]["override"] = {
        "source": "app", "since": soon.isoformat(), "until": soon.isoformat(),
    }
    sample_units[1]["override"] = {
        "source": "remote", "since": soon.isoformat(), "until": None,
    }
    mock_api(sample_units)
    boot_ac(page, base_url)

    row = _row(page, "unit-1")
    line = row.locator(".unit-override")
    expect(row.locator(".row-avatar")).to_have_attribute("data-mark", "override")
    expect(line).to_have_text(f"Overridden · until {soon:%H:%M} ·Resume")
    expect(_row(page, "unit-2").locator(".unit-override")).to_contain_text("until next schedule")
    expect(_row(page, "unit-3").locator(".unit-override")).to_have_count(0)
    expect(_row(page, "unit-3").locator(".row-avatar[data-mark]")).to_have_count(0)
    resume = effective_rect(line.locator("button"))
    assert resume.effective.height >= 44 and resume.effective.width >= 44
    assert effective_rect(row.locator(".action-row-main")).effective.bottom <= resume.effective.top + 1
    assert_no_horizontal_overflow(page)
    surface(page, "ac.overridden")

    row.locator(".action-row-main").click()
    in_sheet = page.locator("#detailOverride")
    expect(in_sheet).to_contain_text("Overridden · until")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/resume") and r.method == "POST"
    ):
        in_sheet.get_by_role("button").click()
    expect(in_sheet).to_be_hidden()
    expect(line).to_have_count(0)
    expect(row.locator(".row-avatar[data-mark]")).to_have_count(0)


def _unit_row_target_is_44px_and_clear_of_its_switch(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    boot_ac(page, base_url)
    row = _row(page, "unit-1")
    main = effective_rect(row.locator(".action-row-main"))
    switch = effective_rect(row.locator(".ac-line-toggle"))
    assert main.effective.height >= 44
    assert switch.effective.height >= 44
    assert main.effective.right <= switch.effective.left
    assert_no_horizontal_overflow(page)


@pytest.mark.chromium_only
def _on_switch_track_is_the_accent_not_green(
    theme: str, page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """An on switch is the app's accent fill, never the success green (#818,
    fleet-config#1200). The expected colour is resolved from the live
    ``--accent-fill`` token so a P3 display (oklch) compares like for like."""
    mock_api(sample_units)
    page.emulate_media(color_scheme=theme)  # type: ignore[arg-type]
    page.goto(f"{base_url}/", wait_until="load")
    page.evaluate("t => localStorage.setItem('home-automation.theme', t)", theme)
    page.reload(wait_until="load")
    page.locator("#tabAc").click()
    page.wait_for_selector("#acUnits .ac-row", state="visible")
    assert page.evaluate("document.documentElement.dataset.theme") == theme

    track = page.locator('#acUnits [data-unit-id="unit-1"] .ac-line-toggle[aria-checked="true"]')
    expect(track).to_be_visible()
    accent, green = page.evaluate(
        """() => {
            const resolve = token => {
                const probe = document.createElement('i');
                probe.style.background = 'var(' + token + ')';
                document.body.appendChild(probe);
                const c = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return c;
            };
            return [resolve('--accent-fill'), resolve('--on')];
        }""",
    )
    assert accent != green, f"{theme}: the accent fill and the success green resolve to the same colour {accent}"
    # Retried against the live element: the row re-renders once more as the page's
    # reads settle, and a one-shot read of a handle can land on the detached copy.
    expect(track).to_have_css("background-color", accent)


def _open_detail(page: Page, base_url: str, unit_id: str) -> None:
    page.goto(f"{base_url}/", wait_until="load")
    page.locator("#tabAc").click()
    page.wait_for_selector("#acUnits .ac-row", state="visible")
    page.locator(f'#acUnits [data-unit-id="{unit_id}"] .action-row-main').click()
    expect(page.locator("#detailDialog")).to_be_visible()


def _open_page(page: Page, name: str) -> None:
    page.locator(f'#detailDialog [data-page-to="{name}"]').click()
    expect(page.locator(f'#detailDialog .unit-sheet-page[data-page="{name}"]')).to_be_visible()


def _sheet_shows_mode_as_the_selected_segment_and_both_vanes(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")  # has both vanes
    expect(page.locator("#detailName")).to_have_text("Office")
    expect(page.locator("#detailDialog")).to_have_attribute("data-save-model", "instant")
    expect(page.locator('#detailMode [aria-pressed="true"]')).to_have_attribute("data-value", "Cool")
    expect(page.locator("#detailRoomLine")).to_have_text("Room 22.5° · cooling")
    expect(page.locator("#detailVanesValue")).to_have_text("Auto · Swing")
    surface(page, "ac.unit-sheet")
    _open_page(page, "vanes")
    expect(page.locator("#detailName")).to_have_text("Vanes")
    expect(page.locator("#detailVaneVerticalRow")).to_be_visible()
    expect(page.locator("#detailVaneHorizontalRow")).to_be_visible()
    surface(page, "ac.unit-sheet-vanes")
    # Back returns to the main page under the unit's name.
    page.locator("#detailBack").click()
    expect(page.locator('#detailDialog .unit-sheet-page[data-page="main"]')).to_be_visible()
    expect(page.locator("#detailName")).to_have_text("Office")
    expect(page.locator("#detailBack")).to_be_hidden()


def _all_dialog_close_buttons_use_compact_44px_targets(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")

    close_buttons = page.locator(".detail-close")
    # 15 + the two presence dialogs (#438) + the network device-group rename
    # dialog (#513) + the reminder editor dialog (#314) + the Wi-Fi walk-test
    # device picker (#547) + the PV-array editor dialog (#pvArrayDialog, #561)
    # + the horizon-point editor dialog (#pvHorizonDialog, #578 part b)
    # + the circuit rename/sign-flip dialog (#circuitDialog, #25)
    # + the iCloud trust-renewal code dialog (#presenceTrustDialog, #659)
    # + the camera preset-name prompt dialog (#cameraPresetNameDialog, #722)
    # + the blind schedule editor dialog (#blindScheduleDialog, #871)
    # + the unit sheet's Back button and the AC schedule editor (#881)
    # + the Security tab's Schedules, Scene capture, Override and Accounts
    # sheets (#882) + the Energy tab's All figures sheet (#883) + the Devices
    # tab's UPS, light, blind schedule, voice satellites, recent interactions
    # and Network sheets (#884) + Home's wake alarm editor and timer sheet
    # (#885) + the twelve Settings sheets (#886) + the Car history sheet
    # (#1121) and its Drive route sheet + the Energy History and Security Detectors Filters & sort
    # sheets + the two Tesla sheets in Settings + the Charger sheet + the build readout's
    # restart sheet + the AC presets sheet's
    # close and back (the unit sheet's pair); the HA capabilities help left
    # the census when #461 made it a folded subsection instead of a modal.
    expect(close_buttons).to_have_count(68)
    # Every close is the vendored modal's icon-button (#906), which owns the
    # invisible 44px target.
    expect(page.locator(".detail-close.icon-button")).to_have_count(68)
    # And every title takes focus on open (vendored modal contract), so the
    # close never opens ringed and no field pops the phone keyboard unasked.
    expect(page.locator('.detail-header h2[tabindex="-1"][autofocus]')).to_have_count(66)

    target = effective_rect(page.locator("#detailClose"))
    # Exact compact-control contract: 34px visual box, 44px effective hit area.
    assert (target.visual.width, target.visual.height) == (34, 34)
    assert (target.effective.width, target.effective.height) == (44, 44)


def _offline_unit_disables_unit_commands_only(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """Offline (#520): every control that writes to the unit goes inert and the
    banner explains why, but the settings stored server-side (name, rule,
    schedules) stay editable."""
    sample_units[0]["reachable"] = False  # unit-1, has both vanes
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")

    expect(page.locator("#detailOffline")).to_be_visible()
    expect(page.locator("#detailRoomLine")).to_have_text("Last read 22.5°")
    expect(page.locator("#detailPower")).to_be_disabled()
    expect(page.locator("#detailTempDown")).to_be_disabled()
    expect(page.locator("#detailTempUp")).to_be_disabled()
    expect(page.locator("#detailMode .segmented-item:enabled")).to_have_count(0)
    expect(page.locator("#detailFanSelect")).to_be_disabled()
    surface(page, "ac.unit-sheet-offline")
    _open_page(page, "vanes")
    expect(page.locator("#detailVaneVertical")).to_be_disabled()
    expect(page.locator("#detailVaneHorizontal")).to_be_disabled()
    page.locator("#detailBack").click()
    _open_page(page, "name")
    expect(page.locator("#detailDisplayName")).to_be_enabled()
    page.locator("#detailBack").click()
    _open_page(page, "rule")
    expect(page.locator("#ruleEnabled")).to_be_enabled()


def _reachable_unit_hides_offline_banner(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    expect(page.locator("#detailOffline")).to_be_hidden()
    expect(page.locator("#detailMode .segmented-item").first).to_be_enabled()
    expect(page.locator("#detailPower")).to_be_enabled()


def _vane_rows_gated_on_capability(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    # unit-2: vertical only.
    _open_detail(page, base_url, "unit-2")
    _open_page(page, "vanes")
    expect(page.locator("#detailVaneVerticalRow")).to_be_visible()
    expect(page.locator("#detailVaneHorizontalRow")).to_be_hidden()


def _no_vane_unit_has_no_vanes_row(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-3")  # no vanes
    expect(page.locator("#detailVanesLink")).to_be_hidden()


def _vane_change_posts_at_once(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    _open_page(page, "vanes")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1") and r.method == "POST"
    ) as info:
        page.locator("#detailVaneVertical").select_option("Swing")
    assert info.value.post_data_json == {"vane_vertical_direction": "Swing"}


def _mode_segment_posts_at_once(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1") and r.method == "POST"
    ) as info:
        page.locator('#detailMode [data-value="Heat"]').click()
    assert info.value.post_data_json == {"operation_mode": "Heat"}
    expect(page.locator('#detailMode [aria-pressed="true"]')).to_have_attribute("data-value", "Heat")
    # The row's avatar follows the mode.
    expect(page.locator('#acUnits [data-unit-id="unit-1"] .row-avatar use')).to_have_attribute(
        "href", "#i-flame"
    )


def _rule_switch_saves_at_once(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    expect(page.locator("#detailRuleValue")).to_have_text("Off")
    _open_page(page, "rule")
    surface(page, "ac.unit-sheet-rule")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/rule") and r.method == "PUT"
    ) as info:
        page.locator("#ruleEnabled").click()
    assert info.value.post_data_json["enabled"] is True
    assert info.value.post_data_json["early_start_enabled"] is False
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/rule") and r.method == "PUT"
    ) as info:
        page.locator("#ruleEarlyStartEnabled").click()
    assert info.value.post_data_json["early_start_enabled"] is True
    # A number saves on change (blur).
    page.locator("#ruleCoolTarget").fill("23")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/rule") and r.method == "PUT"
    ) as info:
        page.locator("#ruleCoolTarget").press("Tab")
    assert info.value.post_data_json["cool_target"] == 23
    page.locator("#detailBack").click()
    expect(page.locator("#detailRuleValue")).to_have_text("Cool 23°")


def _name_saves_on_enter(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    _open_page(page, "name")
    surface(page, "ac.unit-sheet-name")
    page.locator("#detailDisplayName").fill("Fixture den")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/display_name") and r.method == "PUT"
    ) as info:
        page.locator("#detailDisplayName").press("Enter")
    assert info.value.post_data_json == {"display_name": "Fixture den"}
    expect(page.locator('#acUnits [data-unit-id="unit-1"] .action-row-title')).to_have_text("Fixture den")


def _schedules_add_through_the_staged_editor(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    mock_api(sample_units)
    _open_detail(page, base_url, "unit-1")
    expect(page.locator("#detailSchedValue")).to_have_text("None")
    _open_page(page, "schedules")
    expect(page.locator("#schedNote")).to_be_visible()
    surface(page, "ac.unit-sheet-schedules")

    # First entry: an On profile, saved through the staged editor.
    page.locator("#schedAdd").click()
    editor = page.locator("#acScheduleDialog")
    expect(editor).to_be_visible()
    expect(editor).to_have_attribute("data-save-model", "staged")
    surface(page, "ac.ac-schedule-dialog")
    page.locator("#acScheduleTime").fill("07:30")
    # The blinds' day picker: every day on until some are turned off.
    days = page.locator("#acScheduleDays button")
    expect(days).to_have_count(7)
    expect(page.locator('#acScheduleDays button[aria-pressed="true"]')).to_have_count(7)
    for day in ("Sat", "Sun"):
        days.filter(has_text=day).click()
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/schedule") and r.method == "PUT"
    ) as info:
        page.locator("#acScheduleSave").click()
    entries = info.value.post_data_json["entries"]
    assert [e["time"] for e in entries] == ["07:30"]
    assert entries[0]["power"] is True and entries[0]["operation_mode"] == "Cool"
    assert entries[0]["days"] == ["mon", "tue", "wed", "thu", "fri"]
    expect(editor).to_be_hidden()

    # Second entry: Off only powers down, so its profile hides.
    page.locator("#schedAdd").click()
    page.locator("#acScheduleTime").fill("23:00")
    page.locator("#acSchedulePower").select_option("false")
    expect(page.locator("#acScheduleProfile")).to_be_hidden()
    page.locator("#acScheduleSave").click()

    rows = page.locator("#schedList .action-row")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("On · Weekdays")
    expect(rows.nth(1)).to_contain_text("Off · Every day")
    # A reopened entry shows its saved days.
    rows.nth(0).locator(".action-row-main").click()
    expect(page.locator('#acScheduleDays button[aria-pressed="true"]')).to_have_count(5)
    # Just once swaps the days for a date and keeps the profile.
    page.locator("#acScheduleOnce").click()
    expect(page.locator("#acScheduleDaysBlock")).to_be_hidden()
    page.locator("#acScheduleDate").fill("2099-03-04")
    with page.expect_request(
        lambda r: r.url.endswith("/api/units/unit-1/schedule") and r.method == "PUT"
    ) as info:
        page.locator("#acScheduleSave").click()
    entry = info.value.post_data_json["entries"][0]
    assert (entry["date"], entry["operation_mode"]) == ("2099-03-04", "Cool")
    expect(rows.nth(0)).to_contain_text("On · Once · ")
    expect(editor).to_be_hidden()
    page.locator("#detailBack").click()
    expect(page.locator("#detailSchedValue")).to_have_text("2 on")


def _pinned_units_filter_home_as_one_row_with_power_only(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """Pinning a unit from its sheet narrows Home's Climate group to the pinned
    units, each one row whose only control is the power switch (the setpoint
    stays in the sheet); the pin outlives a reload and unpinning restores every
    unit."""
    mock_api(sample_units)
    page.goto(f"{base_url}/", wait_until="load")
    rows = page.locator("#acSummary .ac-row")
    expect(rows).to_have_count(3)
    # Nothing pinned: every unit, no way-out button.
    expect(page.locator("#acAllUnits")).to_be_hidden()

    rows.filter(has_text="Studio").locator(".action-row-main").click()
    expect(page.locator("#detailPin")).to_have_attribute("aria-checked", "false")
    page.locator("#detailPin").click()
    expect(page.locator("#detailPin")).to_have_attribute("aria-checked", "true")
    page.keyboard.press("Escape")

    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Studio")
    expect(page.locator("#climateMeta")).to_have_text("0 running")
    # One row: the power switch is its only control, no setpoint stepper.
    expect(page.locator("#acSummary .action-rows > li")).to_have_count(1)
    expect(rows.first.locator(".ac-line-toggle")).to_have_count(1)
    expect(page.locator("#acSummary").get_by_label("Raise the set temperature")).to_have_count(0)
    expect(page.locator("#acSummary").get_by_label("Lower the set temperature")).to_have_count(0)
    rows.first.locator(".action-row-main").click()
    expect(page.locator("#detailTempUp")).to_be_visible()
    page.keyboard.press("Escape")

    # The pin is this browser's: it survives a reload.
    page.reload(wait_until="load")
    expect(rows).to_have_count(1)
    expect(page.locator("#acAllUnits")).to_have_text("All 3 AC units")

    page.locator("#acAllUnits").click()
    expect(page.locator("#paneAc")).to_be_visible()
    expect(page.locator("#acUnits .ac-row")).to_have_count(3)

    page.locator("#tabHome").click()
    rows.filter(has_text="Studio").locator(".action-row-main").click()
    page.locator("#detailPin").click()
    page.keyboard.press("Escape")
    expect(rows).to_have_count(3)


def _presets_save_then_confirm_what_a_load_switches(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable
) -> None:
    """The list marks the loaded preset; a load says what switches before it is sent."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    winter = {"id": "p1", "name": "Winter", "saved_at": 1767700000, "automatic": False, "units": 3, "schedules": 8}
    listing: Dict = {"presets": [winter], "loaded_id": "p1", "edited": True}
    switches = {"engine_running": True, "switches": [
        {"unit_id": "unit-1", "name": "Office", "action": "off", "operation_mode": None, "failed": False},
        {"unit_id": "unit-2", "name": "Studio", "action": "on", "operation_mode": "Heat", "failed": True},
    ]}
    sent: List[tuple] = []

    def handle(route: Route) -> None:
        req = route.request
        path = req.url.split("/api/hvac/presets", 1)[1]
        if req.method != "GET":
            sent.append((req.method, path, req.post_data_json if req.post_data else None))
        if req.method == "POST" and path == "":
            listing["presets"] = [winter, {**winter, "id": "p2", "name": req.post_data_json["name"]}]
            listing.update(loaded_id="p2", edited=False)
        elif req.method == "PUT" and "description" in req.post_data_json:
            listing["presets"] = [
                {**p, "description": req.post_data_json["description"]} if p["id"] == "p1" else p
                for p in listing["presets"]
            ]
        elif path.endswith("/load"):
            listing.update(loaded_id="p1", edited=False)
        body = switches if path.endswith("/switches") else (
            {**listing, **switches} if path.endswith("/load") else listing)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/hvac/presets", handle)
    page.route("**/api/hvac/presets/**", handle)
    boot_ac(page, base_url)
    expect(page.locator("#acPresetsValue")).to_have_text("Winter · edited")

    page.locator("#acPresetsRow").click()
    surface(page, "ac.presets")
    row = page.locator('#acPresetList [data-preset-id="p1"]')
    expect(row.locator(".chip")).to_have_text("Edited")
    assert row.locator(".action-row-meta-text").evaluate("e => e.scrollWidth <= e.clientWidth")

    # Saving what is in use makes a new preset, and marks it as the loaded one.
    page.locator("#acPresetAdd").click()
    surface(page, "ac.presets-new")
    page.locator("#acPresetNewName").fill("Weekend")
    page.locator("#acPresetNewSave").click()
    expect(page.locator('#acPresetList [data-preset-id="p2"] .chip')).to_have_text("Loaded")
    assert sent == [("POST", "", {"name": "Weekend"})]

    # Asking to load sends nothing: it lists what switches now.
    row.locator(".action-row-main").click()
    surface(page, "ac.presets-item")
    # An empty description asks for one; a typed one is saved when the box loses focus.
    description = page.locator("#acPresetDescription")
    assert description.get_attribute("placeholder").startswith("Add a description")
    expect(description).to_have_value("")
    assert_no_horizontal_overflow(page)
    description.fill("Made-up purpose of this preset.")
    page.locator("#acPresetName").focus()
    expect(page.locator("#acPresetsDialog .sheet-toast")).to_contain_text("Description saved")
    assert sent[1] == ("PUT", "/p1", {"description": "Made-up purpose of this preset."})
    expect(description).to_have_value("Made-up purpose of this preset.")
    page.locator("#acPresetAskLoad").click()
    surface(page, "ac.presets-confirm")
    rows = page.locator("#acPresetSwitches .action-row-text")
    expect(rows).to_have_text(["OfficeTurns off", "StudioTurns on · Heat"])
    assert_no_horizontal_overflow(page)
    assert len(sent) == 2
    page.locator("#acPresetLoad").click()
    expect(page.locator("#acPresetsDialog .sheet-toast")).to_contain_text("not switched: Studio")
    assert sent[2][:2] == ("POST", "/p1/load")
    page.locator("#acPresetsDone").click()
    expect(page.locator("#acPresetsDialog")).to_be_hidden()
    expect(page.locator("#acPresetsValue")).to_have_text("Winter")


# term-app-exempt: the app's own theme storage key, which its boot script reads
_THEME_KEY = "home-automation.theme"
_DESCRIPTION_LEGS = ((390, "light"), (390, "dark"), (772, "light"), (772, "dark"))


def _preset_description_box_fits_phone_and_desktop_in_both_themes(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable,
    leg: tuple = (390, "light"),
) -> None:
    """A long description stays inside the preset page and the box keeps a tappable height."""
    width, theme = leg
    mock_api(sample_units)
    long_text = " ".join(["Made-up words about a preset."] * 30)
    listing = {"presets": [{
        "id": "p1", "name": "Winter", "description": long_text, "saved_at": 1767700000,
        "automatic": False, "units": 3, "schedules": 8,
    }], "loaded_id": None, "edited": False}
    page.route("**/api/hvac/presets", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps(listing)))
    boot_ac(page, base_url)

    def set_theme(pg: Page, name: str) -> None:
        pg.evaluate("([key, name]) => localStorage.setItem(key, name)", [_THEME_KEY, name])
        pg.reload(wait_until="load")

    apply_matrix_leg(page, width, theme, set_theme=set_theme)
    boot_ac(page, base_url)
    assert page.evaluate("document.documentElement.dataset.theme") == theme
    page.locator("#acPresetsRow").click()
    page.locator('#acPresetList [data-preset-id="p1"] .action-row-main').click()
    surface(page, "ac.presets-item")
    box = page.locator("#acPresetDescription")
    expect(box).to_have_value(long_text)
    dialog = page.locator("#acPresetsDialog").bounding_box()
    rect = box.bounding_box()
    assert dialog and rect
    assert rect["x"] >= dialog["x"] and rect["x"] + rect["width"] <= dialog["x"] + dialog["width"]
    assert effective_rect(box).visual.height >= 44
    assert_no_horizontal_overflow(page)


@pytest.mark.own_context  # installs the page clock, which a shared context would keep
def test_ac_tab(
    page: Page, base_url: str, request: pytest.FixtureRequest,
) -> None:
    """AC tab: pane states, row controls (power, setpoint, fan, offline, rule chip), and the unit sheet (mode, vanes, gating, schedules, name)."""
    run_flow(
        request, page, base_url,
        _ac_tab_distinguishes_loading_from_true_empty,
        _ac_tab_shows_contextual_unavailable_state,
        _ac_poll_failure_preserves_units_and_disables_actions,
        _units_snapshot_paints_before_live_refresh,
        _power_toggle_posts_and_rerenders,
        _closing_the_sheet_sends_a_dialled_setpoint,
        _six_fan_speeds_are_a_select_and_post_fan_speed,
        _five_fan_speeds_stay_segmented,
        _offline_unit_row_is_marked_and_inert,
        _offline_unit_row_marked_on_home_summary,
        _row_meta_carries_the_rule_and_the_boost_chip,
        _overridden_unit_shows_the_dot_and_line_until_resumed,
        _unit_row_target_is_44px_and_clear_of_its_switch,
        (_on_switch_track_is_the_accent_not_green, {'theme': 'light'}),
        (_on_switch_track_is_the_accent_not_green, {'theme': 'dark'}),
        _sheet_shows_mode_as_the_selected_segment_and_both_vanes,
        _all_dialog_close_buttons_use_compact_44px_targets,
        _offline_unit_disables_unit_commands_only,
        _reachable_unit_hides_offline_banner,
        _vane_rows_gated_on_capability,
        _no_vane_unit_has_no_vanes_row,
        _vane_change_posts_at_once,
        _mode_segment_posts_at_once,
        _rule_switch_saves_at_once,
        _name_saves_on_enter,
        _schedules_add_through_the_staged_editor,
        _pinned_units_filter_home_as_one_row_with_power_only,
        _presets_save_then_confirm_what_a_load_switches,
        *[(_preset_description_box_fits_phone_and_desktop_in_both_themes, {"leg": leg})
          for leg in _DESCRIPTION_LEGS],
        day_plan_draws_each_room_and_overlays_a_second_preset,
        day_plan_edits_a_draft_by_dragging_and_saves_it_as_a_new_preset,
        day_plan_drops_a_replan_reply_the_draft_has_moved_past,
        # Clock-driven, so last: the page clock stays installed.
        _setpoint_taps_settle_into_one_post,
        _setpoint_stops_at_the_mode_minimum,
    )

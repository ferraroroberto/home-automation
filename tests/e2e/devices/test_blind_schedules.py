"""Blind schedule sheet in the Devices tab's Blinds group (issues #871, #884)."""

from __future__ import annotations

import json
import re
import time
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e._flow import run_flow
from tests.e2e._geometry import assert_no_horizontal_overflow
from tests.e2e._surface import surface

_BLIND = {
    "has_switch": False, "has_cover": True, "metered": False, "category": "qt",
    "has_valid_ip": True, "reachable": True, "switch_on": None, "power_w": None,
    "current_ma": None, "voltage_v": None, "energy_kwh": None, "error": None,
}


def _stub_schedules(page: Page, entries: List[Dict]) -> List[Dict]:
    """Stub GET/PUT /api/blinds/schedules; returns the list of PUT bodies."""
    puts: List[Dict] = []
    store = {"entries": entries}

    def handle(route: Route) -> None:
        if route.request.method == "PUT":
            body = route.request.post_data_json
            puts.append(body)
            store["entries"] = body["entries"]
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"enabled": True, "count": len(store["entries"]),
                                       "entries": store["entries"]}))

    page.route("**/api/blinds/schedules", handle)
    return puts


def _stub_alarm_pairing(page: Page) -> None:
    """Stub GET/PUT /api/blinds/alarm-pairing (#875), off until a PUT."""
    store = {"follow_alarm": False}

    def handle(route: Route) -> None:
        if route.request.method == "PUT":
            store["follow_alarm"] = bool(route.request.post_data_json.get("follow_alarm"))
        route.fulfill(status=200, content_type="application/json", body=json.dumps(store))

    page.route("**/api/blinds/alarm-pairing", handle)


def _boot(page: Page, base_url: str, sample_units, mock_api, mock_energy, mock_tuya,
          entries: List[Dict]) -> List[Dict]:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    mock_tuya([
        {**_BLIND, "device_id": "blind-a", "name": "Test Blind A"},
        {**_BLIND, "device_id": "blind-b", "name": "Test Blind B"},
    ])
    puts = _stub_schedules(page, entries)
    _stub_alarm_pairing(page)
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector("#paneHome", state="visible")
    page.locator("#tabIot").click()
    page.wait_for_selector("#paneIot", state="visible")
    # The group is hidden until a cover exists; the stub above provides two.
    expect(page.locator("#blindsCard")).to_be_visible()
    return puts


def _open_schedule_sheet(page: Page) -> None:
    page.locator("#blindSchedulesOpen").click()
    expect(page.locator("#blindSchedulesSheet")).to_be_visible()


def _blind_schedule_lists_and_adds_an_entry(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    puts = _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [
        {"id": "down", "enabled": True, "time": "21:30", "action": "close",
         "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "targets": [],
         "presence": "any"},
    ])

    # The group row and per-blind buttons are on the group; the schedule row
    # says what is inside its sheet.
    expect(page.locator("#blindsAllUp")).to_be_visible()
    expect(page.locator('[data-device-id="blind-a"] .blind-btn')).to_have_count(3)
    expect(page.locator("#blindSchedulesTail")).to_have_text("1 on")
    assert_no_horizontal_overflow(page)

    # The existing entry renders as a summary row in the schedule sheet.
    _open_schedule_sheet(page)
    rows = page.locator("#blindSchedules .action-row")
    expect(rows).to_have_count(1)
    expect(rows.first.locator(".action-row-title")).to_have_text("21:30")
    expect(rows.first.locator(".action-row-meta")).to_have_text("Down · Every day · All blinds")
    assert_no_horizontal_overflow(page)
    surface(page, "iot.blind-schedules-sheet")

    # Add a weekend "up" for one blind, only when someone is home.
    page.locator("#blindScheduleAdd").click()
    dialog = page.locator("#blindScheduleDialog")
    expect(dialog).to_be_visible()
    page.locator("#blindScheduleTime").fill("07:00")
    page.locator("#blindScheduleAction").select_option("open")
    page.locator("#blindSchedulePresence").select_option("home")
    for day in ("Mon", "Tue", "Wed", "Thu", "Fri"):
        dialog.locator("#blindScheduleDays button", has_text=day).click()
    dialog.locator("#blindScheduleTargets button", has_text="Test Blind B").click()
    expect(dialog.locator("#blindScheduleTargets button", has_text="All blinds")).to_have_attribute(
        "aria-pressed", "false"
    )
    assert_no_horizontal_overflow(page)
    surface(page, "iot.blind-schedule-dialog")
    page.locator("#blindScheduleSave").click()

    expect(rows).to_have_count(2)
    assert len(puts) == 1
    added = next(e for e in puts[0]["entries"] if e["time"] == "07:00")
    assert added["action"] == "open"
    assert added["days"] == ["sat", "sun"]
    assert added["targets"] == ["blind-b"]
    assert added["presence"] == "home"
    expect(rows.first.locator(".action-row-meta")).to_have_text(
        "Up · Weekends · Someone home · Test Blind B"
    )
    expect(page.locator("#blindSchedulesTail")).to_have_text("2 on")
    page.locator("#blindSchedulesSheetDone").click()
    expect(page.locator("#blindSchedulesSheet")).to_be_hidden()


def _schedule_row_tap_opens_editor_and_switch_does_not(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    """The shared row's contract on a migrated schedule list (#912): the text
    column opens the staged editor, the enable switch saves at once and never
    opens it."""
    _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [
        {"id": "down", "enabled": True, "time": "21:30", "action": "close",
         "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "targets": [],
         "presence": "any"},
    ])
    _open_schedule_sheet(page)
    row = page.locator("#blindSchedules .action-row")
    dialog = page.locator("#blindScheduleDialog")
    expect(row).to_have_count(1)

    with page.expect_request(
        lambda r: r.url.endswith("/api/blinds/schedules") and r.method == "PUT"
    ) as request:
        row.locator(".toggle").click()
    assert request.value.post_data_json["entries"][0]["enabled"] is False
    expect(dialog).to_be_hidden()

    row.locator(".action-row-main").click()
    expect(dialog).to_be_visible()
    expect(page.locator("#blindScheduleTime")).to_have_value("21:30")


def _one_off_and_next_run(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    """The shared schedule fields: a saved entry shows its next run, an edit
    hides it, and Just once swaps the days for a date."""
    puts = _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [
        {"id": "down", "enabled": True, "time": "21:30", "action": "close", "days": ["fri"],
         "targets": [], "presence": "any", "date": None, "next_fire": "2099-01-02T21:30:00+01:00"},
        {"id": "past", "enabled": True, "time": "22:30", "action": "close", "days": ["fri"],
         "targets": [], "presence": "any", "date": "2020-01-02", "next_fire": None},
    ])
    _open_schedule_sheet(page)
    rows = page.locator("#blindSchedules .action-row")
    expect(rows.nth(0).locator(".action-row-meta-tail")).to_contain_text("Next: ")
    expect(rows.nth(1).locator(".action-row-meta-tail")).to_have_text("Date passed")
    assert_no_horizontal_overflow(page)

    rows.nth(0).locator(".action-row-main").click()
    expect(page.locator("#blindScheduleNext")).to_contain_text("21:30")
    expect(page.locator("#blindScheduleDateRow")).to_be_hidden()
    page.locator("#blindScheduleOnce").click()
    expect(page.locator("#blindScheduleNext")).to_be_hidden()
    expect(page.locator("#blindScheduleDaysBlock")).to_be_hidden()
    page.locator("#blindScheduleDate").fill("2099-03-04")
    assert_no_horizontal_overflow(page)
    page.locator("#blindScheduleSave").click()
    expect(page.locator("#blindScheduleDialog")).to_be_hidden()
    assert puts[0]["entries"][0]["date"] == "2099-03-04"
    assert puts[0]["entries"][0]["days"] == ["fri"]
    expect(rows.nth(0).locator(".action-row-meta-text")).to_contain_text("Down · Once · ")


def _late_one_off_says_why_it_will_not_run(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    """The server answers with a late one-off switched off, and the
    open sheet says why on its own toast (the page's would be under it)."""
    _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [])

    def switch_off(route: Route) -> None:
        if route.request.method != "PUT":
            route.fallback()
            return
        entries = [{**e, "enabled": False} for e in route.request.post_data_json["entries"]]
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"enabled": False, "count": 0, "entries": entries}))

    page.route("**/api/blinds/schedules", switch_off)
    _open_schedule_sheet(page)
    page.locator("#blindScheduleAdd").click()
    page.locator("#blindScheduleOnce").click()
    page.locator("#blindScheduleDate").fill("2020-01-02")
    page.locator("#blindScheduleSave").click()

    expect(page.locator("#blindScheduleDialog")).to_be_hidden()
    notice = page.locator("#blindSchedulesSheet .sheet-toast")
    expect(notice).to_contain_text("has already passed: saved switched off, so it will not run")
    expect(notice).to_be_in_viewport()
    expect(page.locator("#blindSchedules .toggle")).to_have_attribute("aria-checked", "false")
    assert_no_horizontal_overflow(page)


def _blinds_follow_alarm_switch_saves(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [])

    # #875: one visible, labelled switch in the schedule sheet, off by default.
    _open_schedule_sheet(page)
    switch = page.locator("#blindsFollowAlarm")
    expect(switch).to_be_visible()
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(page.locator("#blindSchedulesSheet .settings-row-label").first).to_have_text(
        "Follow the automatic alarm"
    )
    assert_no_horizontal_overflow(page)

    with page.expect_request(
        lambda r: r.url.endswith("/api/blinds/alarm-pairing") and r.method == "PUT"
    ) as request:
        switch.click()
    assert request.value.post_data_json == {"follow_alarm": True}
    expect(switch).to_have_attribute("aria-checked", "true")
    # The group's schedule row reflects it once the sheet is closed.
    page.locator("#blindSchedulesSheetDone").click()
    expect(page.locator("#blindSchedulesMeta")).to_have_text("Follows alarm")
    expect(page.locator("#blindSchedulesTail")).to_have_text("None")


def _schedule_row_text_is_flush_with_the_sheet_content_edge(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    """#954: the shared row's own padding is for a full-bleed card, so in a sheet
    it stacked on the sheet's padding and the list read 14 px in from the
    "+ Add schedule" button and the follow-alarm row beneath it."""
    _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [
        {"id": "down", "enabled": True, "time": "21:30", "action": "close",
         "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"], "targets": [],
         "presence": "any"},
    ])
    _open_schedule_sheet(page)
    row = page.locator("#blindSchedules .action-row")
    expect(row).to_have_count(1)

    def box(selector: str) -> Dict[str, float]:
        return page.locator(selector).first.bounding_box()

    edge = box("#blindScheduleAdd")  # full width, so its box is the content box
    title = box("#blindSchedules .action-row-title")
    switch = box("#blindSchedules .toggle")
    # The follow-alarm row is a group of its own: its outline is the content box.
    group = box("#blindSchedulesSheet .row-control-group")
    assert abs(title["x"] - edge["x"]) <= 1, (title["x"], edge["x"])
    assert abs(group["x"] - edge["x"]) <= 1, (group["x"], edge["x"])
    assert abs((switch["x"] + switch["width"]) - (edge["x"] + edge["width"])) <= 1, (switch, edge)
    assert abs((group["x"] + group["width"]) - (edge["x"] + edge["width"])) <= 1, (group, edge)


def _blind_sheet_presets_and_timing(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_tuya: Callable,
) -> None:
    """#1524: a blind row opens its sheet with the timed presets; Settings ›
    Blind timing edits the travel times and runs the calibration."""
    _boot(page, base_url, sample_units, mock_api, mock_energy, mock_tuya, [])
    card = {"device_id": "blind-a", "name": "Test Blind A", "down_s": 20.0, "up_s": 24.0,
            "group": "", "position": None, "moving": None, "remaining_s": 0,
            "calibrating": None, "position_at": None, "unknown_reason": "no_full_move"}
    untimed = {**card, "device_id": "blind-b", "name": "Test Blind B",
               "down_s": None, "up_s": None}
    sent: List[tuple] = []

    def handle(route: Route) -> None:
        request = route.request
        if request.method != "GET":
            sent.append((request.method, request.url.split("/api/")[1], request.post_data_json))
        body = ({"device_id": "blind-a", "status": "moving", "goes_up_first": True}
                if request.url.endswith("/preset") else {"blinds": [card, untimed]})
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/api/blinds/timing**", handle)
    page.route("**/api/tuya/*/preset", handle)

    page.locator('[data-device-id="blind-a"] .action-row-main').click()
    sheet = page.locator("#blindSheet")
    expect(sheet).to_be_visible()
    expect(page.locator("#blindSheetPosition")).to_have_text("Position unknown")
    expect(page.locator("#blindSheetNote")).to_contain_text("goes fully up first")
    expect(page.locator("#blindSheetNote")).to_contain_text("No full move recorded yet")
    expect(sheet.locator(".blind-btn")).to_have_count(3)
    assert_no_horizontal_overflow(page)
    surface(page, "iot.blind-sheet")
    sheet.locator('[data-preset="0.5"]').click()
    expect(sheet.locator(".sheet-toast")).to_contain_text("Going fully up first")
    assert sent == [("POST", "tuya/blind-a/preset", {"preset": 0.5})]
    page.locator("#blindSheetDone").click()

    # A recorded position shows with when it was set.
    card.update(position=0.4, position_at=time.time())
    page.locator('[data-device-id="blind-a"] .action-row-main').click()
    expect(page.locator("#blindSheetPosition")).to_have_text(
        re.compile(r"^About 40% down · set \d{1,2}:\d{2}"))
    expect(page.locator("#blindSheetNote")).to_contain_text("are not seen")
    assert_no_horizontal_overflow(page)
    page.locator("#blindSheetDone").click()

    page.locator('[data-device-id="blind-b"] .action-row-main').click()
    expect(sheet.locator('[data-preset="0.25"]')).to_be_disabled()
    page.locator("#blindSheetTiming").click()
    timing = page.locator("#blindTimingSheet")
    expect(timing.locator(".blind-timing-item")).to_have_count(2)
    assert_no_horizontal_overflow(page)
    surface(page, "settings.blind-timing-sheet")

    sent.clear()
    down = timing.locator('[data-device-id="blind-a"] [data-field="down_s"]')
    down.fill("21.5")
    down.press("Tab")
    expect(timing.locator(".sheet-toast")).to_contain_text("Saved")
    assert sent == [("PUT", "blinds/timing/blind-a", {"down_s": 21.5})]

    sent.clear()
    timing.locator('[data-device-id="blind-b"] .button-tint').click()
    step_button = page.locator("#blindCalibrateStep")
    expect(step_button).to_have_text("Start down")
    surface(page, "settings.blind-calibrate-dialog")
    step_button.click()
    expect(step_button).to_have_text("It is at the bottom")
    # Closing mid-run stops the blind.
    with page.expect_response("**/calibrate"):
        page.locator("#blindCalibrateClose").click()
    assert [body["step"] for _, _, body in sent] == ["start", "cancel"]


def test_blind_schedules(
    page: Page, base_url: str, request: pytest.FixtureRequest,
) -> None:
    """Blind schedules: list and add, row tap vs switch, one-off and next run, late one-off notice, follow-alarm switch, row text inset, blind sheet and timing."""
    run_flow(
        request, page, base_url,
        _blind_schedule_lists_and_adds_an_entry,
        _schedule_row_tap_opens_editor_and_switch_does_not,
        _one_off_and_next_run,
        _late_one_off_says_why_it_will_not_run,
        _blinds_follow_alarm_switch_saves,
        _schedule_row_text_is_flush_with_the_sheet_content_edge,
        _blind_sheet_presets_and_timing,
    )

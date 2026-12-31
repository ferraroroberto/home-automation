"""The AC day plan's steps of the AC tab flow (test_ac_tab.py runs them).

The page reads the synthetic plan of `fixtures/day_plan.py`; editing is
planned by the real day-plan computation there, and nothing reaches a unit.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, List

from playwright.sync_api import Locator, Page, Route, expect

from tests.e2e._app import boot_ac
from tests.e2e._geometry import assert_no_horizontal_overflow
from tests.e2e._surface import surface


def day_plan_draws_each_room_and_overlays_a_second_preset(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable, mock_day_plan: Callable
) -> None:
    """The day plan draws every room on one axis, redraws in place, and sends nothing."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    asked = mock_day_plan()
    writes: List[str] = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" and "/api/" in r.url else None)
    boot_ac(page, base_url)

    page.locator("#acDayPlanRow").click()
    surface(page, "ac.day-plan")
    rows = page.locator("#acDayPlanRows .dp-row[data-unit-id]")
    expect(rows.locator(".dp-row-name")).to_have_text(["Office", "Studio", "Loft"])
    expect(page.locator("#acDayPlanPreset")).to_have_value("p2")
    expect(page.locator("#acDayPlanSource")).to_contain_text("recorded on Thu 8 Jan")
    expect(page.locator("#acDayPlanRows .dp-aim-b")).to_have_count(0)
    assert_no_horizontal_overflow(page)

    # A second preset overlays its dashed line in every room, without a reload.
    page.evaluate("() => { window.__dayPlanPage = 1; }")
    page.locator("#acDayPlanCompare").select_option("p1")
    expect(page.locator("#acDayPlanRows .dp-aim-b")).to_have_count(3)
    expect(page.locator("#acDayPlanLegend")).to_contain_text("Winter v1")
    assert "compare=p1" in asked[-1]
    assert page.evaluate("() => window.__dayPlanPage") == 1

    # Weekend asks for a Saturday or a Sunday.
    # The click re-reads the plan and redraws every row; wait for that paint, or
    # a measurement can land on a row being replaced.
    with page.expect_response("**/api/hvac/day-plan?**") as reread:
        page.locator('#acDayPlanKind [data-kind="weekend"]').click()
    reread.value.finished()
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    expect(page.locator('#acDayPlanKind [data-kind="weekend"]')).to_have_attribute("aria-pressed", "true")
    day = page.locator("#acDayPlanDate").input_value()
    assert page.evaluate("d => [0, 6].includes(new Date(d + 'T12:00').getDay())", day)
    assert f"date={day}" in asked[-1]

    # Pointing at a row reads every row at that time.
    box = rows.first.locator("svg").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.6, box["y"] + box["height"] / 2)
    expect(page.locator("#acDayPlanTime")).to_have_text(re.compile(r"^\d\d:\d\d$"))
    expect(rows.first.locator(".dp-row-value")).to_contain_text("On · Heat · aims")

    # On a wide screen the timeline takes the width, not the centred column.
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("() => document.getElementById('acDayPlanRows').clientWidth > 1100")
    assert writes == []
    page.locator("#acDayPlanClose").click()
    expect(page.locator("#acDayPlanDialog")).to_be_hidden()


def _touch_drag(page: Page, x: float, y: float, dx: float, dy: float) -> None:
    """A one-finger drag as real touch input: Chromium's CDP, so touch-action applies."""
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    for i in range(1, 9):
        point = {"x": x + dx * i / 8, "y": y + dy * i / 8}
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [point]})
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    cdp.detach()


def _nudge_then_type_while_replanning(page: Page, off: Locator) -> None:
    """The arrow keys move a focused point; its late re-plan leaves a field taken since alone."""
    draft = "**/api/hvac/day-plan/draft"
    focused = page.locator("#acDayPlanRows .dp-handle:focus")
    off.focus()
    with page.expect_response(draft) as replanned:
        page.keyboard.press("ArrowLeft")
    replanned.value.finished()
    expect(focused).to_have_attribute("data-entry-id", "u2-off")

    held: List[Route] = []
    hold = lambda route: held.append(route)  # noqa: E731 - unroute needs the same object
    page.route(draft, hold)
    with page.expect_request(draft):
        page.keyboard.press("ArrowLeft")
    name = page.locator("#acDayPlanSaveName")
    name.click()
    name.select_text()
    with page.expect_response(draft) as late:
        held[0].fallback()
    late.value.finished()
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    page.keyboard.type("Typed early")
    expect(name).to_have_value("Typed early")
    page.unroute(draft, hold)


def day_plan_edits_a_draft_by_dragging_and_saves_it_as_a_new_preset(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable, mock_day_plan: Callable,
    browser_name: str,
) -> None:
    """Dragging a point edits a draft and redraws it; saving makes a new preset and nothing else."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    calls = mock_day_plan()
    boot_ac(page, base_url)
    page.locator("#acDayPlanRow").click()
    studio = page.locator('#acDayPlanRows .dp-row[data-unit-id="unit-2"]')
    expect(studio.locator(".dp-row-name")).to_have_text("Studio")
    expect(studio.locator(".dp-handle")).to_have_count(0)

    page.locator("#acDayPlanEditStart").click()
    expect(studio.locator(".dp-handle")).to_have_count(3)
    expect(page.locator("#acDayPlanEditNote")).to_have_text("Draft of Winter v2: no changes yet.")
    expect(page.locator("#acDayPlanLegend")).to_contain_text("Winter v2 (saved)")
    expect(page.locator("#acDayPlanPreset")).to_be_disabled()
    expect(page.locator("#acDayPlanSave")).to_be_disabled()

    # Up with the mouse: the 18:00 switch-on's set temperature rises in 0.5° steps.
    on = studio.locator('.dp-handle[data-entry-id="u2-on"]')
    expect(on).to_have_attribute("aria-label", "Studio: on Heat at 18:00, 20.5°")
    on.scroll_into_view_if_needed()
    box = on.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] - 20, steps=6)
    page.mouse.up()
    expect(on).to_have_attribute("aria-label", re.compile(r"at 18:00, (2[1-9]|3\d)(\.[05])?°"))
    expect(studio.locator(".dp-row-changes")).to_contain_text("Winter v2: From 00:00")
    expect(page.locator("#acDayPlanEditNote")).to_have_text("Draft of Winter v2: 1 change, not saved.")

    # Sideways by touch at phone width: the 07:30 switch-off moves later.
    off = studio.locator('.dp-handle[data-entry-id="u2-off"]')
    off.scroll_into_view_if_needed()
    box = off.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    if browser_name == "chromium":
        _touch_drag(page, x, y, 40, 0)
    else:  # WebKit has no CDP; a pointer drag drives the same handler
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + 40, y, steps=6)
        page.mouse.up()
    expect(off).to_have_attribute("aria-label", re.compile(r"^Studio: off at (0[89]|1\d):[0-5][05]$"))
    expect(page.locator("#acDayPlanEditNote")).to_have_text("Draft of Winter v2: 2 changes, not saved.")
    assert calls.saved == [] and calls.writes == []

    _nudge_then_type_while_replanning(page, off)

    # Save as preset posts the draft as a new preset; the original is untouched.
    page.locator("#acDayPlanSaveName").fill("Winter v3")
    page.locator("#acDayPlanSave").click()
    expect(page.locator("#acDayPlanEditNote")).to_contain_text("Saved as Winter v3")
    expect(page.locator("#acDayPlanPreset")).to_have_value("p3")
    expect(studio.locator(".dp-handle")).to_have_count(0)
    expect(page.locator("#acDayPlanLoad")).to_be_visible()
    assert [body["name"] for body in calls.saved] == ["Winter v3"]
    saved = calls.saved[0]["settings"]["schedules"]["unit-2"]
    assert saved[0]["time"] != "07:30" and saved[1]["set_temperature"] > 20.5
    assert calls.writes == []

    # Load hands over to the Presets sheet's confirm step, which reads the plan first.
    page.route("**/api/hvac/presets/p3/switches", lambda route: route.fulfill(
        status=200, content_type="application/json", body=json.dumps({"engine_running": True, "switches": []})))
    page.locator("#acDayPlanLoad").click()
    expect(page.locator("#acDayPlanDialog")).to_be_hidden()
    expect(page.locator("#acPresetsTitle")).to_have_text("Load Winter v3")
    expect(page.locator("#acPresetLoad")).to_be_enabled()
    assert calls.writes == []


def _release(page: Page, route: Route) -> None:
    """Let a held draft planning answer, and wait until the page has had its say on it."""
    with page.expect_response("**/api/hvac/day-plan/draft") as reply:
        route.fallback()
    reply.value.finished()
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def day_plan_drops_a_replan_reply_the_draft_has_moved_past(
    page: Page, base_url: str, sample_units: List[Dict], mock_api: Callable, mock_day_plan: Callable
) -> None:
    """A late re-plan never brings back a saved or discarded draft, nor an older plan."""
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    calls = mock_day_plan()
    boot_ac(page, base_url)
    page.locator("#acDayPlanRow").click()
    handles = page.locator("#acDayPlanRows .dp-handle")
    off = page.locator('#acDayPlanRows .dp-handle[data-unit-id="unit-2"][data-entry-id="u2-off"]')
    held: List[Route] = []
    draft = "**/api/hvac/day-plan/draft"
    hold = lambda route: held.append(route)  # noqa: E731 - unroute needs the same object

    def edit_then_hold_a_replan(ask: Callable[[], None]) -> None:
        page.locator("#acDayPlanEditStart").click()
        off.focus()
        with page.expect_response(draft) as first:
            page.keyboard.press("ArrowLeft")
        first.value.finished()
        held.clear()
        page.route(draft, hold)
        with page.expect_request(draft):
            ask()
        wait_for_held(1)

    def wait_for_held(count: int) -> None:
        # The request can be seen before the route handler has stored it.
        for _ in range(100):
            if len(held) >= count:
                return
            page.wait_for_timeout(50)

    def nudge() -> None:
        off.focus()
        page.keyboard.press("ArrowLeft")

    def change_day() -> None:
        page.locator('#acDayPlanKind [data-kind="weekend"]').click()

    for ask in (nudge, change_day):
        edit_then_hold_a_replan(ask)
        page.locator("#acDayPlanDiscard").click()
        _release(page, held[0])
        expect(handles).to_have_count(0)
        page.unroute(draft, hold)

    # Two replies out of order: the newer plan stays on screen.
    edit_then_hold_a_replan(nudge)
    with page.expect_request(draft):
        nudge()
    wait_for_held(2)
    _release(page, held[1])
    newest = off.get_attribute("aria-label")
    _release(page, held[0])
    expect(off).to_have_attribute("aria-label", newest)
    page.unroute(draft, hold)
    page.locator("#acDayPlanDiscard").click()

    edit_then_hold_a_replan(nudge)
    page.locator("#acDayPlanSaveName").fill("Winter v3")
    page.locator("#acDayPlanSave").click()
    expect(page.locator("#acDayPlanEditNote")).to_contain_text("Saved as Winter v3")
    _release(page, held[0])
    expect(handles).to_have_count(0)
    page.unroute(draft, hold)
    assert calls.writes == []

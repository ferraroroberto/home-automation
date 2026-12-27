"""The AC tab's manual-override step: the dot, the line and Resume (a step of ``test_ac_tab``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List

from playwright.sync_api import Locator, Page, expect

from tests.e2e._app import boot_ac
from tests.e2e._geometry import assert_no_horizontal_overflow, effective_rect
from tests.e2e._surface import surface


def _row(page: Page, unit_id: str) -> Locator:
    return page.locator(f'#acUnits [data-unit-id="{unit_id}"]')


def overridden_unit_shows_the_dot_and_line_until_resumed(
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
    # Phone: three lines in one rhythm, the block centred in the row, and the
    # 44px target kept off the name line and inside the row.
    box = effective_rect(row).visual
    title = effective_rect(row.locator(".action-row-title")).visual
    meta = effective_rect(row.locator(".action-row-meta")).visual
    words = effective_rect(line.locator(".unit-override-text")).visual
    assert abs(words.top - meta.bottom) <= 1
    border = row.evaluate("el => parseFloat(getComputedStyle(el).borderTopWidth)")
    assert abs((title.top - box.top - border) - (box.bottom - words.bottom)) <= 1
    assert resume.effective.top >= title.bottom - 1
    assert resume.effective.bottom <= box.bottom + 1
    assert line.locator("button").evaluate(
        """el => { const r = el.getBoundingClientRect(), a = getComputedStyle(el, '::after');
        const x = r.left + r.width / 2;
        return [r.top + parseFloat(a.top) + 1, r.bottom - parseFloat(a.bottom) - 1]
          .every(y => document.elementFromPoint(x, y) === el); }"""
    )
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

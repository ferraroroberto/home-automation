"""Shared browser-suite helpers for booting the PWA.

Kept out of `conftest.py` because they are plain functions, not fixtures: the
per-feature `test_*.py` modules that were split out of the old monolithic
`test_tabs.py` (home-automation#634) all open the app the same way, and one
copy is better than eight.
"""

from __future__ import annotations

import json
from typing import Callable

from playwright.sync_api import Page, expect

# The fleet design review's LAYOUT-10 budget (fleet-config#1354): px a tab's
# first card may grow between its first paint and its settled height.
LAYOUT_10_MAX_GROWTH_PX = 8

# Holds every browser fetch of one endpoint until the test releases it. The
# request itself still goes through Playwright's routing (and its stubs) once
# released, so the held read returns exactly what the test stubbed.
_HOLD_READS_SCRIPT = """
(() => {
  const heldUrl = %s;
  const originalFetch = window.fetch.bind(window);
  let release;
  const released = new Promise(function (resolve) { release = resolve; });
  // Chained, so a test holding several endpoints releases them all at once.
  const releasePrevious = window.__e2eReleaseHeldReads;
  window.__e2eReleaseHeldReads = function () { if (releasePrevious) releasePrevious(); release(); };
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : input.url;
    if (url === heldUrl || url.endsWith(heldUrl)) {
      return released.then(function () { return originalFetch(input, init); });
    }
    return originalFetch(input, init);
  };
})();
"""


def boot_home(page: Page, base_url: str) -> None:
    """Open the app and wait for the Home pane to be painted.

    Every navigation in this suite waits for ``load``: WebKit fires
    DOMContentLoaded while stylesheets are still pending, so a computed style or
    a rect read after it can be that of the unstyled page.
    """
    page.goto(f"{base_url}/", wait_until="load")
    page.wait_for_selector("#paneHome", state="visible")


def open_settings(page: Page) -> None:
    """Open Settings from the visible pane's header gear (#779: no tab).

    Settings replaced the Net tab and holds the configuration cards that used
    to sit on the other tabs; every pane's page header carries the gear.
    """
    page.locator("main.app > section.pane:not([hidden]) .settings-open-btn").click()
    page.wait_for_selector("#paneSettings", state="visible")
    # Rows fill from their own reads; a surface captured before they land
    # differs from one captured after.
    wait_reads_settled(page, "#paneSettings")


def wait_reads_settled(page: Page, pane: str) -> None:
    """Wait until nothing visible in ``pane`` still says it is reading."""
    expect(page.locator(pane)).not_to_contain_text("Reading", use_inner_text=True)


def hide_toast(page: Page) -> None:
    """Keep the toast out of a surface it is not part of.

    A failed background read raises one that is on screen or gone depending on
    when the capture runs.
    """
    page.add_style_tag(content="#toast { display: none !important; }")


def open_settings_sheet(page: Page, sheet_id: str) -> None:
    """Open Settings, then the sheet one of its rows names (#886).

    Settings is inset groups since #886: each row carries
    ``data-settings-sheet`` and opens that sheet, which holds the controls
    the row's closed card held before. Settings has no gear of its own, so
    an already-open page is reused.
    """
    if not page.locator("#paneSettings").is_visible():
        open_settings(page)
    page.locator(f'#paneSettings [data-settings-sheet="{sheet_id}"]').click()
    page.wait_for_selector(f"#{sheet_id}", state="visible")


def hold_reads(page: Page, endpoint: str) -> Callable[[], None]:
    """Hold the page's reads of ``endpoint`` until the returned ``release()``.

    Makes a panel's loading state observable without a timer: assert the
    loading state, call ``release()``, then assert what the read produced.
    It replaces a fixed 750 ms delay that every loading test slept through,
    and that a loaded box could outrun (home-automation#778). Call it before
    the page loads, since it installs an init script.
    """
    page.add_init_script(_HOLD_READS_SCRIPT % json.dumps(endpoint))
    return lambda: page.evaluate("window.__e2eReleaseHeldReads()")


def boot_ac(page: Page, base_url: str) -> None:
    """Open the app on the AC tab once its own read of the units has drawn the rows."""
    page.goto(f"{base_url}/", wait_until="load")
    # Home's boot read already drew the AC rows, so they are visible the moment
    # the tab opens; the tab's own read then redraws them. Wait for that read
    # and its render, or a measurement can land on a row being replaced and
    # read a detached node's all-zero rect (the intermittent red seen in #906).
    with page.expect_response("**/api/units") as units:
        page.locator("#tabAc").click()
    units.value.finished()
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    page.wait_for_selector("#acUnits .ac-row", state="visible")

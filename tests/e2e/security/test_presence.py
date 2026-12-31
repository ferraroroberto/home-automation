"""Presence in the Security pane — rows, states, settings layout, this-device.

Loading vs true-empty, contextual unavailability, stale-preserving refresh
failures, the compact right-aligned settings controls, and the diagnostic-only
"This device" row.
"""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, List

import pytest
from playwright.sync_api import Page, Route, expect

from tests.e2e._app import boot_home, hold_reads, open_settings_sheet
from tests.e2e._flow import run_flow
from tests.e2e._geometry import apply_matrix_leg
from tests.e2e._surface import surface


@pytest.mark.chromium_only
def _presence_distinguishes_loading_from_true_empty(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence({
        "available": True,
        "total_count": 0,
        "located_count": 0,
        "home_count": 0,
        "away_count": 0,
        "unknown_count": 0,
        "all_away": False,
        "home_radius_m": 200,
        "entities": [],
        "diagnostics": {
            "available": True,
            "reason": "ok",
            "detail": "",
            "refreshed_at": "2026-06-22T10:00:00+00:00",
        },
    })
    release = hold_reads(page, "/api/presence")
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()

    expect(page.locator("#presenceList")).to_have_attribute("data-state", "loading")
    expect(page.locator("#presenceList .empty-state-message")).to_have_text(
        "Reading presence…"
    )
    release()
    expect(page.locator("#presenceList")).to_have_attribute("data-state", "empty")
    expect(page.locator("#presenceList .empty-state-message")).to_have_text(
        "No presence entities configured"
    )
    surface(page, "security.presence-empty")


@pytest.mark.chromium_only
def _presence_shows_contextual_unavailable_state(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    page.route(
        "**/api/presence",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail":"icloud.example.internal timed out after 10 seconds"}',
        ),
    )
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()

    expect(page.locator("#presenceList")).to_have_attribute("data-state", "error")
    expect(page.locator("#presenceList .empty-state-message")).to_have_text(
        "Presence unavailable"
    )
    expect(page.locator("#toast")).not_to_contain_text("icloud.example.internal")
    surface(page, "security.presence-unavailable")


@pytest.mark.chromium_only
def _presence_refresh_failure_preserves_last_good_rows(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()
    expect(page.locator("#presenceList .presence-row")).to_have_count(3)

    page.route(
        "**/api/presence",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"detail":"icloud.example.internal timed out after 10 seconds"}',
        ),
    )
    page.locator("#tabHome").click()
    page.locator("#tabSecurity").click()

    expect(page.locator("#presenceList")).to_have_attribute("data-state", "stale")
    expect(page.locator("#presenceList .presence-row")).to_have_count(3)
    expect(page.locator("#presenceSummary")).to_have_text("1 home · 1 away · 1 unknown")
    expect(page.locator("#presenceNote")).to_contain_text("Last updated")
    expect(page.locator("#presenceNote")).to_contain_text("live data unavailable")
    expect(page.locator("#presenceKidsHome")).to_be_disabled()
    expect(page.locator("#presenceNote")).not_to_contain_text(
        "icloud.example.internal"
    )
    surface(page, "security.presence-stale")


def _presence_settings_use_compact_right_aligned_controls(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    boot_home(page, base_url)
    # Settings since #779; two sheets of Settings › Home & people since #886.
    boxes = {}
    for sheet_id, control_ids in (
        ("homeLocationSheet", ["locationLabel", "locationLat", "locationLon"]),
        ("presenceAutomationSheet", [
            "presenceAutoEnabled",
            "presenceArmMinutes",
            "presenceStaleMinutes",
            "presenceDisarmOnArrival",
        ]),
    ):
        open_settings_sheet(page, sheet_id)
        sheet_boxes = {
            control_id: page.locator(f"#{control_id}").bounding_box()
            for control_id in control_ids
        }
        assert all(box is not None for box in sheet_boxes.values())
        # Borderless rows: every row is a 44px target and no field draws a box.
        rows = page.locator(f"#{sheet_id} .presence-settings .row-control")
        for index in range(rows.count()):
            assert rows.nth(index).bounding_box()["height"] >= 44
        fields = page.locator(f"#{sheet_id} .presence-settings :is(.row-control-input, .settings-row-input)")
        assert fields.evaluate_all(
            "els => els.every(el => getComputedStyle(el).borderTopWidth === '0px')"
        )
        # Typed values share one right edge; the switches share theirs.
        for kind in ("input", "button"):
            edges = {
                round(box["x"] + box["width"])
                for control_id, box in sheet_boxes.items()
                if page.locator(f"#{control_id}").evaluate("el => el.tagName.toLowerCase()") == kind
            }
            assert len(edges) <= 1, sheet_boxes
        boxes.update(sheet_boxes)
        surface(
            page,
            "settings.home-location-sheet" if sheet_id == "homeLocationSheet"
            else "settings.presence-automation-sheet",
        )
        page.locator(f"#{sheet_id} [data-sheet-done]").click()
        expect(page.locator(f"#{sheet_id}")).to_be_hidden()

    assert set(boxes) >= {"locationLabel", "locationLat", "presenceArmMinutes", "presenceDisarmOnArrival"}


@pytest.mark.chromium_only
def _security_tab_renders_presence_spike(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    boot_home(page, base_url)

    page.locator("#tabSecurity").click()

    expect(page.locator("#paneSecurity")).to_be_visible()
    expect(page.locator("#presenceSummary")).to_have_text("1 home · 1 away · 1 unknown")
    expect(page.locator(".presence-row")).to_have_count(3)
    expect(page.locator(".presence-row.is-home")).to_contain_text("Home Phone")
    expect(page.locator(".presence-row.is-away")).to_contain_text("Away Phone")
    expect(page.locator(".presence-row.is-unknown")).to_contain_text("Keys")


@pytest.mark.chromium_only
def _kids_home_is_a_switch_on_the_glance_card(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """#882: "Kids home" is a switch row on the Security glance card, one tap
    from the tab (inside a closed People card before, #805)."""
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    puts: List[Dict] = []

    def handle_kids(route: Route) -> None:
        puts.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body="{}")

    page.route("**/api/presence/kids_home_override", handle_kids)
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()

    switch = page.locator(".security-glance #presenceKidsHome")
    expect(switch).to_have_attribute("role", "switch")
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(switch).to_have_accessible_name("Kids home")
    expect(switch).to_be_enabled()
    switch.click()

    expect(page.locator("#toast")).to_contain_text("Kids home on")
    assert puts == [{"active": True}]


@pytest.mark.chromium_only
def _dont_arm_when_away_is_a_switch_below_kids_home(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """The one-shot "Don't arm when away" switch sits directly below Kids home."""
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    puts: List[Dict] = []

    def handle_skip(route: Route) -> None:
        puts.append(json.loads(route.request.post_data or "{}"))
        route.fulfill(status=200, content_type="application/json", body="{}")

    page.route("**/api/presence/skip_away_arm_override", handle_skip)
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()

    rows = page.locator(".security-glance .security-glance-rows > li")
    expect(rows).to_have_count(2)
    expect(rows.nth(1).locator("#presenceSkipAwayArm")).to_have_count(1)
    switch = page.locator(".security-glance #presenceSkipAwayArm")
    expect(switch).to_have_attribute("role", "switch")
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(switch).to_have_attribute("data-track", "presence.skip-away-arm")
    expect(switch).to_have_accessible_name("Don't arm when away")
    expect(rows.nth(1)).to_contain_text("turns off after use")
    expect(switch).to_be_enabled()
    switch.click()

    expect(page.locator("#toast")).to_contain_text("Don't arm when away on")
    assert puts == [{"active": True}]


@pytest.mark.chromium_only
def _dont_arm_when_away_on_shows_when_it_clears(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable, clear: str, meta: str,
) -> None:
    """While on, the card says it clears on the next away or return, or that a
    clear the server could not save is not confirmed — never a bare "off"."""
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence({
        "available": True,
        "entities": [],
        "diagnostics": {"available": True, "reason": "ok", "detail": "", "refreshed_at": None},
        "automation": {"auto_arm_enabled": True, "arm_away_after_s": 900, "stale_after_s": 3600, "auto_disarm_enabled": True},
        "skip_away_arm_override": True,
        "skip_away_arm_override_at": "2026-11-06T08:00:00+00:00",
        "skip_away_arm_clear": clear,
        "skip_away_arm_clear_error": None,
    })
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()

    switch = page.locator(".security-glance #presenceSkipAwayArm")
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(page.locator("#presenceSkipAwayArmMeta")).to_contain_text(meta)


@pytest.mark.chromium_only
def _this_device_presence_is_diagnostic_only(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    page.add_init_script("""
        // term-app-exempt: this app's fixed identifier
        localStorage.setItem('home-automation.thisDevicePresence', 'true');
        // term-app-exempt: this app's fixed identifier
        localStorage.setItem('home-automation.thisDeviceLocation', JSON.stringify({
          lat: 0,
          lon: 0,
          accuracy: 8,
          last_seen: new Date().toISOString(),
        }));
    """)
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    boot_home(page, base_url)

    page.locator("#tabSecurity").click()

    expect(page.locator("#presenceSummary")).to_have_text("1 home · 1 away · 1 unknown")
    expect(page.locator(".presence-row")).to_have_count(4)
    expect(page.locator(".presence-row").first).to_contain_text("This device")
    expect(page.locator(".presence-row").first).to_contain_text("Browser GPS · diagnostic only")
    expect(page.locator("#presenceRefreshNote")).to_contain_text("not used for alarm automation")


@pytest.mark.chromium_only
def _presence_icloud_account_rows_offer_trust_renewal(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """Issue #659: one row per configured Apple ID in the Accounts sheet —
    who, whether its session is trusted, and a Renew trust button. Renewal is
    confirm-gated; a stubbed ``code_sent`` opens the 6-digit code dialog.
    Fixture names only (public repo)."""

    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence({
        "available": True,
        "total_count": 0, "located_count": 0, "home_count": 0, "away_count": 0,
        "unknown_count": 0, "all_away": False, "home_radius_m": 200,
        "entities": [],
        "diagnostics": {
            "available": True,
            "reason": "ok",
            "detail": "",
            "refreshed_at": "2026-06-22T10:00:00+00:00",
            "accounts": [
                {"label": "1", "available": True, "reason": "ok", "detail": "",
                 "entity_count": 2, "display_name": "Fixture One", "trusted": True},
                {"label": "2", "available": True, "reason": "ok", "detail": "",
                 "entity_count": 1, "display_name": "two@example.com", "trusted": False},
            ],
        },
        "automation": {"auto_arm_enabled": False, "arm_away_after_s": 900,
                       "stale_after_s": 3600, "auto_disarm_enabled": False},
    })
    begins: List[str] = []

    def begin(route: Route) -> None:
        begins.append(route.request.url)
        route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({
                "account": "2", "display_name": "two@example.com", "status": "code_sent",
                "detail": "Apple pushed a 6-digit code to the account's trusted devices.",
                "trusted": False,
            }),
        )

    page.route("**/api/presence/icloud/2/trust/begin", begin)
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()
    # The Accounts row says one needs you before it is opened (#882).
    expect(page.locator(".presence-accounts-chip")).to_have_text("1 needs you")
    expect(page.locator(".presence-accounts-chip")).to_have_attribute("data-tone", "attention")
    page.locator("#presenceAccountsOpen").click()
    expect(page.get_by_test_id("presence-accounts-sheet")).to_be_visible()

    rows = page.get_by_test_id("presence-account-row")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("Fixture One")
    expect(rows.nth(0)).to_have_class(re.compile(r"\bis-trusted\b"))
    expect(rows.nth(1)).to_contain_text("two@example.com")
    expect(rows.nth(1)).to_contain_text("untrusted")
    expect(rows.nth(1)).to_have_class(re.compile(r"\bis-untrusted\b"))
    renew = rows.nth(1).get_by_test_id("presence-account-renew")
    expect(renew).to_have_text("Renew trust")
    surface(page, "security.presence-accounts-sheet")

    # Confirm-gated: cancel sends nothing; confirm hits begin, code dialog opens.
    renew.click()
    expect(page.locator("#confirmDialog")).to_be_visible()
    expect(page.locator("#confirmMessage")).to_contain_text("two@example.com")
    surface(page, "shared.confirm-dialog")
    expect(page.locator("#confirmCancel")).to_have_class(re.compile(r"\bbutton-ghost\b"))
    page.locator("#confirmCancel").click()
    expect(page.locator("#confirmDialog")).to_be_hidden()
    assert begins == []

    renew.click()
    page.locator("#confirmClose").click()
    expect(page.locator("#confirmDialog")).to_be_hidden()
    assert begins == []

    renew.click()
    page.locator("#confirmOk").click()
    expect(page.get_by_test_id("presence-trust-dialog")).to_be_visible()
    expect(page.locator("#presenceTrustHint")).to_contain_text("6-digit code")
    expect(page.get_by_test_id("presence-trust-code")).to_be_focused()
    expect(page.get_by_test_id("presence-trust-verify")).to_be_enabled()
    assert len(begins) == 1
    surface(page, "security.presence-trust-dialog")


@pytest.mark.chromium_only
def _presence_icloud_account_needing_terms_offers_no_trust_renewal(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """Issue #736: an account Apple holds until updated terms are accepted shows
    that state and the account holder's remedy, with no Renew trust button —
    renewal would re-sign in and hit the same refusal. The healthy account's
    row keeps its button. Fixture names only (public repo)."""

    mock_api(sample_units)
    mock_energy()
    mock_security()
    terms_detail = (
        "Apple requires this Apple Account to accept updated iCloud terms. Sign in "
        "at icloud.com or on one of the account's devices and accept them; Find My "
        "recovers on the next background refresh."
    )
    mock_presence({
        "available": True,
        "total_count": 0, "located_count": 0, "home_count": 0, "away_count": 0,
        "unknown_count": 0, "all_away": False, "home_radius_m": 200,
        "entities": [],
        "diagnostics": {
            "available": True,
            "reason": "partial",
            "detail": "1 of 2 iCloud accounts need re-auth (account 1)",
            "refreshed_at": "2026-06-22T10:00:00+00:00",
            "accounts": [
                {"label": "1", "available": False, "reason": "terms_required",
                 "detail": terms_detail, "entity_count": 0,
                 "display_name": "Fixture One", "trusted": None},
                {"label": "2", "available": True, "reason": "ok", "detail": "",
                 "entity_count": 1, "display_name": "two@example.com", "trusted": True},
            ],
        },
        "automation": {"auto_arm_enabled": False, "arm_away_after_s": 900,
                       "stale_after_s": 3600, "auto_disarm_enabled": False},
    })
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()
    page.locator("#presenceAccountsOpen").click()

    rows = page.get_by_test_id("presence-account-row")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_have_class(re.compile(r"\bis-broken\b"))
    expect(rows.nth(0)).to_contain_text("updated terms")
    expect(rows.nth(0)).to_contain_text("icloud.com")
    expect(rows.nth(0)).not_to_contain_text("broken:")
    expect(rows.nth(0).get_by_test_id("presence-account-renew")).to_have_count(0)
    expect(rows.nth(1).get_by_test_id("presence-account-renew")).to_have_text("Renew trust")
    surface(page, "security.presence-accounts-broken")


def _presence_open_map_pill_has_chip_horizontal_padding(
    theme: str, page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """The detail's "Open map" link keeps the chip's 8px side padding (#958).

    Computed padding alone would pass a rule that is overridden later, so the
    rendered inset of the label inside its border box is measured as well.
    """
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence()
    # The embedded map frame points at a third party; no test touches it.
    page.route("https://www.openstreetmap.org/**", lambda route: route.abort())
    boot_home(page, base_url)
    apply_matrix_leg(page, 390, theme)

    page.locator("#tabSecurity").click()
    page.locator('.presence-row[data-entity-id="home-phone"] .action-row-main').click()
    link = page.locator("#presenceMapLink")
    expect(link).to_be_visible()

    sides = link.evaluate(
        """el => {
          const cs = getComputedStyle(el);
          const box = el.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(el);
          const text = range.getBoundingClientRect();
          return {
            padLeft: parseFloat(cs.paddingLeft),
            padRight: parseFloat(cs.paddingRight),
            insetLeft: text.left - box.left,
            insetRight: box.right - text.right,
          };
        }"""
    )
    assert sides["padLeft"] == 8 and sides["padRight"] == 8, sides
    # The 1px border sits inside the box edge, so the label inset is at least
    # the padding, never less.
    assert sides["insetLeft"] >= 8 and sides["insetRight"] >= 8, sides
    surface(page, "security.presence-dialog")


def _presence_watch_sheet_says_it_is_display_only(
    page: Page, base_url: str, sample_units: List[Dict],
    mock_api: Callable, mock_energy: Callable, mock_security: Callable,
    mock_presence: Callable,
) -> None:
    """A GPS watch uses the ordinary person sheet and names its source."""
    mock_api(sample_units)
    mock_energy()
    mock_security()
    mock_presence({
        "available": True,
        "entities": [{
            "entity_id": "device_tracker.example_watch_location",
            "name": "Example Watch",
            "latitude": 0.1,
            "longitude": 0.0,
            "last_seen": "2026-06-22T09:45:00+00:00",
            "distance_from_home_m": 1100.0,
            "at_home": False,
            "display_name": None,
            "hidden": False,
            "source": "home_assistant",
            "stale": False,
        }],
        "diagnostics": {"available": True, "reason": "ok", "detail": "", "refreshed_at": None},
    })
    boot_home(page, base_url)
    page.locator("#tabSecurity").click()
    page.locator(".presence-row .action-row-main").click()

    expect(page.locator("#presenceDetailSource")).to_have_text("Watch · display only")
    expect(page.locator("#presenceDetailPlace")).to_have_text("Fixture Place")
    expect(page.locator("#presenceDetailLastSeen")).not_to_have_text("—")
    expect(page.locator("#presenceMapFrame")).to_be_visible()
    surface(page, "security.presence-dialog")


def test_presence(
    page: Page, base_url: str, request: pytest.FixtureRequest,
) -> None:
    """Presence: pane states, compact settings, glance-card switches, clear-state copy, diagnostics, iCloud trust renewal, map pill in both themes."""
    run_flow(
        request, page, base_url,
        _presence_distinguishes_loading_from_true_empty,
        _presence_shows_contextual_unavailable_state,
        _presence_refresh_failure_preserves_last_good_rows,
        _presence_settings_use_compact_right_aligned_controls,
        _security_tab_renders_presence_spike,
        _kids_home_is_a_switch_on_the_glance_card,
        _dont_arm_when_away_is_a_switch_below_kids_home,
        (_dont_arm_when_away_on_shows_when_it_clears, {'clear': 'ok', 'meta': 'clears on away/return'}),
        (_dont_arm_when_away_on_shows_when_it_clears, {'clear': 'not_confirmed', 'meta': 'not confirmed'}),
        _this_device_presence_is_diagnostic_only,
        _presence_icloud_account_rows_offer_trust_renewal,
        _presence_icloud_account_needing_terms_offers_no_trust_renewal,
        _presence_watch_sheet_says_it_is_display_only,
        (_presence_open_map_pill_has_chip_horizontal_padding, {'theme': 'light'}),
        (_presence_open_map_pill_has_chip_horizontal_padding, {'theme': 'dark'}),
    )

"""Remote-control security contract: this app's redirect, replay and ticket behaviour.

Contract: docs/ratchets/safety/security-ratchet.md ("Safe remote control"); the checks live in
fleet_ratchets.security_contract. The security ratchet reads this file and, with
`require_contract = true`, fails the gate while a control is neither called nor exempted.
"""

from __future__ import annotations

from fleet_ratchets.security_contract import assert_redirect_to_metadata_refused

from src.safe_outbound import OutboundRefused, fetch


def test_a_redirect_to_the_metadata_address_is_refused() -> None:
    # Every outbound fetch of this app (the alarm-scene Telegram photo send) goes through
    # `src.safe_outbound.fetch`; loopback is allowed only so the first hop can be the test's own server.
    assert_redirect_to_metadata_refused(lambda url: fetch(url, allow_loopback=True), refused=OutboundRefused)


# security-contract-exempt: replay: the only webhook routes (POST /api/presence/webhook and /api/presence/webhooks/{person_id}/{state}) are called by phone automations that send a static bearer secret and no delivery id or signed timestamp, so a ReplayGuard has nothing to key on; the route only sets one person's home/away state, which a repeat leaves unchanged

# security-contract-exempt: ticket: the app serves no WebSocket route (no @router.websocket, no add_websocket_route) and the page opens no WebSocket to it, so there is no socket ticket to mint or redeem

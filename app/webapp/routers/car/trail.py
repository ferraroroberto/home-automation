"""The phones' trip trail: ``POST /api/trail/owntracks``, tailnet only.

A household phone running OwnTracks in HTTP mode posts each location here
(``docs/energy/car-trail.md`` sets it up). The route is off the bearer-token
gate (a phone app cannot send the app's token), so it checks three things
itself, in this order:

1. **The tailnet.** The caller's address must be a Tailscale one, with no
   header a proxy or tunnel adds. So nothing outside the tailnet reaches it,
   even if the app were ever put behind a tunnel. This PC's own loopback is
   refused too: only a phone posts here, and a page open in this PC's browser
   must not be able to.
2. **The phone.** OwnTracks signs in with HTTP Basic auth: the user name is
   the device id declared in ``config/car_trail.json`` and the password is
   that phone's secret from ``.env``. An undeclared device is refused and
   logged.
3. **The point.** A ``_type: location`` message with a valid ``lat``,
   ``lon`` and ``tst`` is stored under the device id; anything else OwnTracks
   sends (a waypoint, a transition, a status) is accepted and dropped.

OwnTracks resends a point it could not deliver, so a point is stored once per
device and second. The answer is the empty JSON array OwnTracks expects.
Coordinates are never logged.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import time
from typing import Any, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request

from src.devices.car import tesla_history, trail
from src.local_caller import forwarded_by_proxy
from src.pools import ON_DEMAND, run_in
from src.safe_files.safe_body import limited_body
from src.secret_compare import secrets_match

#: A phone that was offline sends its queued locations in one body.
MAX_FIX_BYTES = 1024 * 1024

logger = logging.getLogger(__name__)

router = APIRouter()

INGEST_PATH = "/api/trail/owntracks"
# Tailscale gives each device an address from these ranges (CGNAT and its ULA).
_TAILNET_NETWORKS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
# OwnTracks queues points while offline and sends them later; older than this
# is not a trip this app could still match to a drive.
_MAX_AGE_S = 30 * 86400
# A phone clock a little ahead is fine; a point from the future is not.
_MAX_AHEAD_S = 600
# One request carries one location; a batch this long is not OwnTracks.
_MAX_BATCH = 100


def from_tailnet(request: Request) -> bool:
    """Whether the caller is a tailnet device, and not behind a proxy or tunnel."""
    if forwarded_by_proxy(request.headers):
        return False
    host = (request.client.host if request.client else "") or ""
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in _TAILNET_NETWORKS)


def _basic_credentials(request: Request) -> Optional[Tuple[str, str]]:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return None
    try:
        user, sep, password = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return (user.strip(), password) if sep else None


def _authenticated_device(request: Request) -> str:
    credentials = _basic_credentials(request)
    if credentials is None:
        raise HTTPException(status_code=401, detail="sign in with the device id and its secret",
                            headers={"WWW-Authenticate": 'Basic realm="car-trail"'})
    device_id, password = credentials
    if device_id not in trail.load_devices():
        logger.warning("⚠️ Car trail: refused a point from undeclared device %r", device_id[:32])
        raise HTTPException(status_code=403, detail="device is not declared")
    secret = trail.device_secret(device_id)
    if not secret or not secrets_match(password, secret):
        logger.warning("⚠️ Car trail: refused a point from %s with a wrong or unset secret", device_id)
        raise HTTPException(status_code=401, detail="wrong device secret",
                            headers={"WWW-Authenticate": 'Basic realm="car-trail"'})
    return device_id


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def parse_location(device_id: str, message: Any, now: float) -> Optional[trail.TrailPoint]:
    """A trail point from one OwnTracks message, or ``None`` when it is not a usable location."""
    if not isinstance(message, dict) or message.get("_type") != "location":
        return None
    lat, lon, tst = _number(message.get("lat")), _number(message.get("lon")), _number(message.get("tst"))
    if lat is None or lon is None or tst is None:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or not (now - _MAX_AGE_S <= tst <= now + _MAX_AHEAD_S):
        return None
    speed, accuracy = _number(message.get("vel")), _number(message.get("acc"))
    return trail.TrailPoint(
        device=device_id, ts=int(tst), lat=lat, lon=lon,
        # OwnTracks reports -1 or nothing when it has no speed.
        speed_kmh=speed if speed is not None and speed >= 0 else None,
        accuracy_m=accuracy if accuracy is not None and accuracy >= 0 else None,
    )


@router.post(INGEST_PATH)
async def post_owntracks(request: Request) -> List[Any]:
    """Store the locations an OwnTracks phone sent; answer the empty array it expects."""
    if not from_tailnet(request):
        raise HTTPException(status_code=403, detail="the car trail is reachable over the tailnet only")
    device_id = await run_in(ON_DEMAND, _authenticated_device, request)
    try:
        body = json.loads(await limited_body(request, MAX_FIX_BYTES) or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="body is not JSON") from exc
    messages = body if isinstance(body, list) else [body]
    if len(messages) > _MAX_BATCH:
        raise HTTPException(status_code=413, detail="too many messages in one request")
    now = time.time()
    points = [p for p in (parse_location(device_id, m, now) for m in messages) if p is not None]
    if points:
        stored = await run_in(ON_DEMAND, tesla_history.record_trail_points, points)
        logger.info("📍 Car trail: %d new of %d point(s) from %s", stored, len(points), device_id)
    return []

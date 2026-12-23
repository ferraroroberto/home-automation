"""Find Tuya devices again after their LAN addresses move, e.g. a router reboot.

Runtime control reads each device's address from ``devices.json``, so a new DHCP
lease leaves the device offline until that address is rewritten.
:class:`RediscoveryTrigger` decides when that is worth doing and
:func:`reconcile` does it, over the LAN only: the network map (router and access
point, matched by MAC) first, the broadcast scan for what the map cannot
explain. Nothing here reaches the Tuya Cloud or writes to a device.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Optional

from src.devices.tuya import tuya_client
from src.network.network_client import resolve_ips_by_mac
from src.network.network_types import _normalise_mac
from src.pools import BACKGROUND, run_in

logger = logging.getLogger("tuya")

COOLDOWN_S = 600.0
# One silent device is usually just powered off; several point at the network.
FAILING_DEVICES_TRIGGER = 2
# Two missed pings in a row make an outage; one is a lost packet.
_OUTAGE_MISSES = 2
# Devices rejoin Wi-Fi after the router itself answers; scanning sooner misses them.
_SETTLE_S = 120.0
# Past this many misses the ping is no longer believed, so a router that stops
# answering ping cannot switch rediscovery off for good.
_MAX_HOLD_MISSES = 60

ROUTER_BACK = "router back after an outage"
DEVICES_FAILING = "several devices not answering"


class RediscoveryTrigger:
    """When to reconcile: after a router outage or a run of device failures,
    at most once per :data:`COOLDOWN_S`."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last_run: Optional[float] = None
        self._recovered_at: Optional[float] = None
        self._router_seen = False
        self._misses = 0

    def observe_router(self, reachable: bool) -> None:
        """Record one router ping. A router never seen up cannot have an outage."""
        if not reachable:
            if self._router_seen:
                self._misses += 1
            return
        if self._misses >= _OUTAGE_MISSES:
            logger.info("ℹ️ Router answers again after %d missed ping(s)", self._misses)
            self._recovered_at = self._clock()
        self._router_seen = True
        self._misses = 0

    def due(self, failing: int) -> Optional[str]:
        """The reason to reconcile now, or ``None``. A reason starts the cooldown."""
        if 0 < self._misses <= _MAX_HOLD_MISSES:
            return None  # router silent: a scan now would only spend the cooldown
        now = self._clock()
        if self._last_run is not None and now - self._last_run < COOLDOWN_S:
            return None
        if self._recovered_at is not None:
            if now - self._recovered_at < _SETTLE_S:
                return None
            reason = ROUTER_BACK
        elif failing >= FAILING_DEVICES_TRIGGER:
            reason = DEVICES_FAILING
        else:
            return None
        self._recovered_at = None
        self._last_run = now
        return reason


@dataclass(frozen=True)
class Rediscovery:
    """What one reconciliation did."""

    updated: tuple[str, ...]  # device ids whose stored address changed
    unlocated: tuple[str, ...]  # failing devices neither source could place
    scanned: bool
    found: int  # scan responders
    error: str = ""

    @property
    def confirmed(self) -> bool:
        """False whenever part of the job could not be established."""
        return not self.error and not self.unlocated and not (self.scanned and not self.found)


async def reconcile(reason: str) -> Rediscovery:
    """Rewrite moved addresses in ``devices.json`` and log the outcome.

    The map only moves devices that are failing: a lease row can outlive its
    device, so it never overrides an address that may still work. The scan runs
    after a router outage, when a failing device is left unexplained, or when
    the map disagrees with another stored address.
    """
    infos = await run_in(BACKGROUND, tuya_client.list_devices)
    stored = {info.device_id: info.ip for info in infos if info.has_valid_ip}
    macs = {info.device_id: _normalise_mac(info.mac) for info in infos if info.device_id in stored}
    failing = tuya_client.failing_device_ids()

    table = await resolve_ips_by_mac(mac for mac in macs.values() if mac)
    mapped = {device_id: table[mac] for device_id, mac in macs.items() if mac in table}
    moved = {
        device_id: {"ip": ip}
        for device_id, ip in mapped.items()
        if device_id in failing and ip != stored[device_id]
    }
    disagrees = any(ip != stored[i] for i, ip in mapped.items() if i not in failing)
    scanned = reason == ROUTER_BACK or disagrees or bool(failing - moved.keys())

    updated: list[str] = []
    located: set[str] = set()
    found, error = 0, ""
    try:
        if moved:
            updated += await run_in(BACKGROUND, tuya_client.apply_discovered_addresses, moved)
            located |= moved.keys()
        if scanned:
            scan = await run_in(BACKGROUND, tuya_client.rescan_addresses)
            found = scan["found"]
            updated += scan["updated"]
            located |= scan["addresses"].keys()
    except Exception as exc:  # noqa: BLE001 — reported as not confirmed, retried next cooldown
        error = str(exc) or type(exc).__name__

    result = Rediscovery(
        updated=tuple(dict.fromkeys(updated)),
        unlocated=tuple(sorted(failing - located)),
        scanned=scanned,
        found=found,
        error=error,
    )
    tuya_client.clear_backoff(result.updated)
    _log(reason, result)
    return result


def _log(reason: str, result: Rediscovery) -> None:
    scan = f"{result.found} responder(s)" if result.scanned else "not needed"
    if result.confirmed:
        logger.info(
            "✅ Tuya rediscovery (%s): %d address(es) updated, LAN scan %s",
            reason, len(result.updated), scan,
        )
        return
    logger.warning(
        "⚠️ Tuya rediscovery not confirmed (%s): %d address(es) updated, "
        "%d failing device(s) not located, LAN scan %s%s",
        reason, len(result.updated), len(result.unlocated), scan,
        f", error: {result.error}" if result.error else "",
    )

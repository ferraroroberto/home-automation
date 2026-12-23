"""Background task: re-find Tuya devices whose LAN addresses moved.

Pings the router to notice it coming back after an outage, watches the Tuya
client's failing devices, and runs :mod:`src.devices.tuya.tuya_rediscovery` when
either says so. Never on a request path.
"""

from __future__ import annotations

import asyncio
import logging
import os

from dotenv import load_dotenv

from app.webapp._task_loop import run_loop
from app.webapp.routers.home.tuya import TUYA_SNAPSHOT
from src.devices.tuya import tuya_client
from src.devices.tuya.tuya_rediscovery import COOLDOWN_S, RediscoveryTrigger, reconcile
from src.network.network_host import _ping_reachable
from src.pools import PROBE, run_in

logger = logging.getLogger(__name__)

_TICK_S = 30.0


async def _tick(trigger: RediscoveryTrigger, router_host: str) -> None:
    if router_host:
        trigger.observe_router(await run_in(PROBE, _ping_reachable, router_host, 1))
    reason = trigger.due(len(tuya_client.failing_device_ids()))
    if reason is None:
        return
    result = await reconcile(reason)
    if result.updated:
        TUYA_SNAPSHOT.invalidate()


def start_tuya_address_monitor() -> "asyncio.Task":
    """Start the monitor and return its task."""
    load_dotenv(override=True)
    router_host = (os.getenv("NETWORK_ROUTER_HOST") or "").strip()
    trigger = RediscoveryTrigger()
    return asyncio.create_task(
        run_loop(
            lambda: _tick(trigger, router_host),
            _TICK_S,
            logger=logger,
            name="Tuya address monitor",
            start_msg=(
                "🔌 Tuya address monitor started (cooldown %.0f min; router watch %s)"
                % (COOLDOWN_S / 60, "on" if router_host else "off: NETWORK_ROUTER_HOST unset")
            ),
            tick_fail_msg="⚠️ Tuya rediscovery not confirmed: %s",
        ),
        name="tuya-address-monitor",
    )

"""Fail-closed switch that stops every device write in a test process.

Each function that sends a command to real hardware (Tuya plugs, lights and
blinds, the MELCloud units, the RISCO panel, Elgato lights, camera PTZ, the
Hyper-V VM, the router and access point, Home Assistant services, and the
Google Calendar insert) calls :func:`refuse_if_blocked` before any network I/O. The test suite sets
``HOME_AUTOMATION_NO_ACTUATE=1`` at import, and the e2e server boots with it,
so a test that forgets to fake a device fails loudly instead of moving the
real one. The live app never sets it, so this check is a no-op there.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger("actuation_guard")

NO_ACTUATE_ENV = "HOME_AUTOMATION_NO_ACTUATE"


class ActuationBlocked(RuntimeError):
    """A device write was refused because ``HOME_AUTOMATION_NO_ACTUATE=1``."""


def actuation_blocked() -> bool:
    """Whether device writes are refused in this process (read on every call)."""
    return os.environ.get(NO_ACTUATE_ENV) == "1"


def refuse_if_blocked(action: str) -> None:
    """Raise :class:`ActuationBlocked` for ``action`` when writes are refused."""
    if actuation_blocked():
        logger.error("❌ Device write refused (%s=1): %s", NO_ACTUATE_ENV, action)
        raise ActuationBlocked(f"Device write refused ({NO_ACTUATE_ENV}=1): {action}")

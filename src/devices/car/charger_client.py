"""V2C Trydan home charger: local read and control, pinned by MAC address.

UI-free core over the charger's own LAN HTTP API, which has no login:

* ``GET /RealTimeData`` — one JSON object with everything the unit measures;
* ``GET /read/<Key>`` — one stored setting as plain text;
* ``GET /write/<Key>=<value>`` — change a setting; the body is ``OK``.

**Address.** ``V2C_CHARGER_MAC`` in ``.env`` identifies the unit. Its DHCP lease
can move, so the address is found from the MAC through the network inventory,
kept in memory, and looked up again when a read fails.

**Unknown is not zero.** A field that is missing or not a number is ``None``,
and a failed read has no reading at all, so no caller can mistake an
unreachable charger for an idle one.

**The current setting.** ``RealTimeData``'s ``Intensity`` is what the unit
offers the car at that moment: 0 with nothing plugged in. The setting itself is
``/read/Intensity``, so the set current is read and confirmed there.

**Writes** check the reading first (which also proves the address is still the
charger's), send the command once and read the setting back. A write whose
answer was lost is settled by that read-back, never by sending it again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional, Tuple

import aiohttp
from dotenv import load_dotenv

from src._numbers import optional_float
from src.network.device_address import is_mac
from src.devices.actuation_guard import refuse_if_blocked
from src.network.network_client import resolve_ip_by_mac

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 5.0
#: A lookup reads the access point and the router, so a charger that stays
#: unreachable is looked up at this spacing, not on every poll.
_LOOKUP_RETRY_S = 300.0
#: The unit applies a command within about a second; the read-back allows for a slow one.
_CONFIRM_TRIES = 5
_CONFIRM_WAIT_S = 1.0
#: The current range the Trydan accepts, whatever its own min and max settings say.
_HARD_MIN_A = 6
_HARD_MAX_A = 32


class ChargerConfigError(RuntimeError):
    """No charger is set up on this install."""


class ChargerValueError(ValueError):
    """A requested setting is outside what the unit accepts."""


class ChargerCommandError(RuntimeError):
    """The charger did not answer, or did not confirm a command."""


class ChargeState(str, Enum):
    """What the unit says about the car. ``UNKNOWN`` covers a missing or new code."""

    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    CHARGING = "charging"
    FAULT = "fault"
    UNKNOWN = "unknown"


# Codes 4 to 6 are the unit's leak, control-pilot and ventilation faults.
_CHARGE_STATES: Dict[Optional[int], ChargeState] = {
    0: ChargeState.DISCONNECTED,
    1: ChargeState.CONNECTED,
    2: ChargeState.CHARGING,
    4: ChargeState.FAULT,
    5: ChargeState.FAULT,
    6: ChargeState.FAULT,
}
_FLAGS: Dict[Optional[int], bool] = {0: False, 1: True}


def derive_charge_state(code: Optional[int]) -> ChargeState:
    """The state behind the unit's ``ChargeState`` code; a missing or new code is unknown."""
    return _CHARGE_STATES.get(code, ChargeState.UNKNOWN)


@dataclass(frozen=True)
class ChargerReading:
    """One read of the unit. ``None`` means the unit did not say."""

    ts: int
    state: ChargeState
    power_w: Optional[float]
    session_kwh: Optional[float]
    charge_time_s: Optional[int]
    current_l1_a: Optional[float]
    current_l2_a: Optional[float]
    current_l3_a: Optional[float]
    paused: Optional[bool]
    locked: Optional[bool]
    dynamic: Optional[bool]
    set_current_a: Optional[int]
    min_current_a: int
    max_current_a: int
    # The unit's own meter clamp. Grid is positive when importing.
    house_w: Optional[float]
    solar_w: Optional[float]
    grid_w: Optional[float]

    @property
    def charging(self) -> Optional[bool]:
        """Whether a car is charging; ``None`` when the state is unknown."""
        return None if self.state is ChargeState.UNKNOWN else self.state is ChargeState.CHARGING

    @property
    def plugged_in(self) -> Optional[bool]:
        """Whether a car is plugged in; ``None`` when a fault or an unknown state hides it."""
        if self.state in (ChargeState.FAULT, ChargeState.UNKNOWN):
            return None
        return self.state is not ChargeState.DISCONNECTED

    @property
    def fault(self) -> bool:
        return self.state is ChargeState.FAULT


@dataclass(frozen=True)
class ChargerStatus:
    """Whether a charger is set up, and its reading, ``None`` when it did not answer."""

    configured: bool
    reading: Optional[ChargerReading] = None


# Process-lifetime memory, never written back: a lookup costs one inventory read.
_host: Optional[str] = None
_next_lookup: float = 0.0
_lock = asyncio.Lock()


def reset_state() -> None:
    """Forget the resolved address (tests)."""
    global _host, _next_lookup, _lock
    _host, _next_lookup, _lock = None, 0.0, asyncio.Lock()


def configured_mac() -> Optional[str]:
    """The charger's MAC from ``.env``, or ``None`` when no charger is set up."""
    load_dotenv(override=True)
    mac = (os.getenv("V2C_CHARGER_MAC") or "").strip()
    if not mac:
        return None
    if not is_mac(mac):
        logger.warning("⚠️ V2C_CHARGER_MAC is not a MAC address — the charger is not read")
        return None
    return mac


# --------------------------------------------------------------- transport
async def _get_text(host: str, path: str) -> str:
    """One GET against the unit. Raises :class:`ChargerCommandError` without the address."""
    timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_S)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # security-exempt: the address is the owner-configured charger's own LAN lease, which safe_outbound would refuse as private
            async with session.get(f"http://{host}{path}", allow_redirects=False) as response:
                if response.status != 200:
                    raise ChargerCommandError(f"the charger answered HTTP {response.status}")
                return await response.text()
    except asyncio.TimeoutError as exc:
        raise ChargerCommandError("the charger did not answer in time") from exc
    except (aiohttp.ClientError, OSError, UnicodeDecodeError) as exc:
        raise ChargerCommandError(f"the charger could not be reached ({type(exc).__name__})") from exc


async def _lookup(mac: str) -> Optional[str]:
    """The charger's current address from the network inventory, at most every few minutes."""
    global _next_lookup
    now = time.monotonic()
    if now < _next_lookup:
        return None
    _next_lookup = now + _LOOKUP_RETRY_S
    return await resolve_ip_by_mac(mac)


# ----------------------------------------------------------------- parsing
def _number(raw: Dict[str, Any], key: str) -> Optional[float]:
    value = optional_float(raw.get(key))
    return value if value is not None and math.isfinite(value) else None


def _whole(raw: Dict[str, Any], key: str) -> Optional[int]:
    value = _number(raw, key)
    return None if value is None else int(value)


def _limits(raw: Dict[str, Any]) -> Tuple[int, int]:
    """The unit's own min and max current, held inside what the hardware accepts."""
    low = _whole(raw, "MinIntensity")
    high = _whole(raw, "MaxIntensity")
    low = _HARD_MIN_A if low is None else min(max(low, _HARD_MIN_A), _HARD_MAX_A)
    high = _HARD_MAX_A if high is None else min(max(high, _HARD_MIN_A), _HARD_MAX_A)
    return low, max(low, high)


def parse_reading(body: str, set_current: Optional[str], ts: int) -> ChargerReading:
    """A reading from ``RealTimeData``'s body and the ``/read/Intensity`` text (pure)."""
    try:
        raw = json.loads(body)
    except ValueError as exc:
        raise ChargerCommandError("the charger's answer was not readable") from exc
    # Another device that took over the old address can answer valid JSON too.
    if not isinstance(raw, dict) or "ChargeState" not in raw:
        raise ChargerCommandError("the answer did not come from a Trydan charger")
    # A non-zero SlaveError is a fault between the unit and its meter clamp, so
    # the three meter figures are left out rather than shown as real.
    meter_ok = _whole(raw, "SlaveError") == 0
    low, high = _limits(raw)
    return ChargerReading(
        ts=ts,
        state=derive_charge_state(_whole(raw, "ChargeState")),
        power_w=_number(raw, "ChargePower"),
        session_kwh=_number(raw, "ChargeEnergy"),
        charge_time_s=_whole(raw, "ChargeTime"),
        current_l1_a=_number(raw, "IntensityMeasure_L1"),
        current_l2_a=_number(raw, "IntensityMeasure_L2"),
        current_l3_a=_number(raw, "IntensityMeasure_L3"),
        paused=_FLAGS.get(_whole(raw, "Paused")),
        locked=_FLAGS.get(_whole(raw, "Locked")),
        dynamic=_FLAGS.get(_whole(raw, "Dynamic")),
        set_current_a=_whole({"value": set_current}, "value"),
        min_current_a=low,
        max_current_a=high,
        house_w=_number(raw, "HousePower") if meter_ok else None,
        solar_w=_number(raw, "FVPower") if meter_ok else None,
        grid_w=_number(raw, "GridPower") if meter_ok else None,
    )


# ------------------------------------------------------------------- reads
async def _read_setting(host: str, key: str) -> Optional[str]:
    try:
        return (await _get_text(host, f"/read/{key}")).strip()
    except ChargerCommandError as exc:
        logger.info("ℹ️ Charger setting %s unreadable: %s", key, exc)
        return None


async def _read_at(host: str) -> ChargerReading:
    body = await _get_text(host, "/RealTimeData")
    ts = int(time.time())
    parse_reading(body, None, ts)  # refuse another device before asking it for more
    return parse_reading(body, await _read_setting(host, "Intensity"), ts)


async def _read_live(mac: str) -> Tuple[str, ChargerReading]:
    """The charger's address and a fresh reading. Caller holds the lock."""
    global _host
    failure = ChargerCommandError("the charger was not found on the network")
    if _host is not None:
        try:
            return _host, await _read_at(_host)
        except ChargerCommandError as exc:
            failure = exc
    found = await _lookup(mac)
    if found is None or found == _host:
        raise failure
    logger.info("🔌 Charger %s", "found on the network" if _host is None else "moved to a new address")
    # Kept before the read: if that read fails, the next poll still knows where to ask.
    _host = found
    return found, await _read_at(found)


async def fetch_status() -> ChargerStatus:
    """The charger's status. Never raises: an unreachable unit has no reading."""
    mac = configured_mac()
    if mac is None:
        return ChargerStatus(configured=False)
    try:
        async with _lock:
            _, reading = await _read_live(mac)
    except ChargerCommandError as exc:
        logger.warning("⚠️ Charger read failed: %s", exc)
        return ChargerStatus(configured=True)
    return ChargerStatus(configured=True, reading=reading)


# ------------------------------------------------------------------ writes
async def _confirm(host: str, key: str, value: int) -> bool:
    """Whether the unit's own stored setting now reads ``value``."""
    for attempt in range(_CONFIRM_TRIES):
        if attempt:
            await asyncio.sleep(_CONFIRM_WAIT_S)
        if optional_float(await _read_setting(host, key)) == value:
            return True
    return False


async def _write(key: str, value: int, label: str, *, check_current: bool = False) -> ChargerReading:
    refuse_if_blocked(f"charger {label}")
    mac = configured_mac()
    if mac is None:
        raise ChargerConfigError("no charger is set up")
    async with _lock:
        host, before = await _read_live(mac)
        if check_current and not before.min_current_a <= value <= before.max_current_a:
            raise ChargerValueError(
                f"the current must be between {before.min_current_a} and {before.max_current_a} A"
            )
        try:
            answer = (await _get_text(host, f"/write/{key}={value}")).strip()
            if answer != "OK":
                logger.warning("⚠️ Charger %s: unexpected answer to the command", label)
        except ChargerCommandError as exc:
            logger.warning("⚠️ Charger %s: %s; checking whether it was applied", label, exc)
        if not await _confirm(host, key, value):
            raise ChargerCommandError(f"the charger did not confirm: {label}")
        logger.info("🔌 Charger confirmed: %s", label)
        return await _read_at(host)


async def set_paused(paused: bool) -> ChargerReading:
    """Pause charging, or let it start again. Returns the reading after the read-back."""
    return await _write("Paused", int(paused), "pause" if paused else "start")


async def set_dynamic(on: bool) -> ChargerReading:
    """Switch the unit's own solar and load balancing (dynamic mode) on or off."""
    return await _write("Dynamic", int(on), f"dynamic mode {'on' if on else 'off'}")


async def set_current(amps: int) -> ChargerReading:
    """Set the charging current, within the limits the unit reports."""
    return await _write("Intensity", int(amps), f"current {int(amps)} A", check_current=True)

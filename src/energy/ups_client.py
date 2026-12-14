"""Local UPS status read over NUT or Windows USB-HID battery telemetry."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from src._backoff import BackoffTracker
from src._console_encoding import console_encoding
from src._no_window import NO_WINDOW
from src._numbers import optional_float

logger = logging.getLogger("ups")

# Backoff for a persistently-failing local NUT source: a NUT
# server that isn't running gets its upsc.exe/usbhid-ups.exe subprocess
# re-spawned (and timed out after 5-8s) on every ~15s poll tick otherwise.
# Not per-device — there's exactly one local UPS — just one tracker per NUT
# path, since either can be available independently of the other. The cadence
# is ``BackoffTracker``'s own defaults (15 s base, 300 s cap).


_backoff_lock = threading.Lock()
_nut_backoff = BackoffTracker()
_nut_direct_backoff = BackoffTracker()

_UNKNOWN_RUNTIME_MINUTES = {71582788, 4294967295}
# Subprocess budgets for the UPS reads, which feed the unattended low-battery
# shutdown trigger. Estimates, not measurements: ``upsc`` only talks to a NUT
# server on loopback, so 5 s is generous for a healthy one while a wedged one
# still frees the poll thread quickly. ``usbhid-ups -d 1`` and the WMI
# ``Win32_Battery`` query enumerate USB/WMI, which can stall on first touch,
# hence 8 s. Raising any of them delays the next poll tick by the same amount.
_UPSC_TIMEOUT_S = 5
_USBHID_TIMEOUT_S = 8
_WIN32_BATTERY_TIMEOUT_S = 8
# Charge at or below this raises the "Charge below N%" alarm and is handed to
# the NUT driver as ``lowbatt``; above it a battery alarm contradicting a
# healthy charge + live runtime is dropped. One number so they cannot disagree.
_LOW_CHARGE_PCT = 20
# Portable NUT-for-Windows lives inside the repo under the gitignored
# ``_local/`` umbrella (co-located so deps aren't scattered; never committed).
_PORTABLE_NUT_ROOT = (
    Path(__file__).resolve().parents[2]
    / "_local"
    / "nut"
    / "nut-2.8.5"
    / "NUT-for-Windows-x86_64-SNAPSHOT-2.8.5.4499-master"
    / "mingw64"
).resolve()
_PORTABLE_NUT_UPSC = _PORTABLE_NUT_ROOT / "bin" / "upsc.exe"
_PORTABLE_NUT_USBHID = _PORTABLE_NUT_ROOT / "bin" / "usbhid-ups.exe"


@dataclass(frozen=True)
class UpsState:
    """Flattened UPS status for the dashboard."""

    available: bool
    source: str
    name: Optional[str] = None
    model: Optional[str] = None
    manufacturer: Optional[str] = None
    serial: Optional[str] = None
    status: str = "unknown"
    mains_online: Optional[bool] = None
    battery_charge_pct: Optional[float] = None
    runtime_seconds: Optional[int] = None
    load_pct: Optional[float] = None
    load_w: Optional[float] = None
    input_voltage_v: Optional[float] = None
    output_voltage_v: Optional[float] = None
    battery_voltage_v: Optional[float] = None
    nominal_power_w: Optional[float] = None
    nominal_va: Optional[float] = None
    replace_battery: Optional[bool] = None
    alarms: Tuple[str, ...] = ()
    error: Optional[str] = None
    updated_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _try_nut_source(backoff: BackoffTracker, label: str, read_fn) -> Optional[UpsState]:
    """Attempt one NUT read path, gated by its own backoff.

    Returns the state on success, or ``None`` to fall through — either because
    the attempt failed (backoff escalated) or because it's still within a
    prior failure's backoff window (skipped without spawning a subprocess).
    """
    with _backoff_lock:
        remaining = backoff.seconds_remaining()
    if remaining is not None:
        logger.debug("NUT %s still backed off (%.0fs remaining) — skipping", label, remaining)
        return None
    try:
        nut = read_fn()
    except Exception as exc:  # noqa: BLE001
        with _backoff_lock:
            delay = backoff.record_failure()
        logger.info("ℹ️ NUT %s unreachable; backing off %.0fs before next attempt: %s", label, delay, exc)
        return None
    if not nut.available:
        return None
    with _backoff_lock:
        backoff.record_success()
    return nut


def fetch_ups_state() -> UpsState:
    """Read the local USB UPS state, preferring NUT when configured/available."""
    nut = _try_nut_source(_nut_backoff, "upsc", _read_nut)
    if nut is not None:
        return nut
    nut = _try_nut_source(_nut_direct_backoff, "usbhid-ups direct", _read_nut_direct)
    if nut is not None:
        return nut

    try:
        return _read_windows_battery()
    except Exception as exc:  # noqa: BLE001
        logger.warning("⚠️ Failed to read UPS status: %s", exc)
        return UpsState(
            available=False,
            source="none",
            error=str(exc),
            updated_at=_now(),
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_int(value: object) -> Optional[int]:
    n = optional_float(value)
    if n is None:
        return None
    return int(round(n))


def _clean_text(value: object) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _read_nut() -> UpsState:
    """Read NUT with ``upsc`` when installed.

    ``UPS_NUT_DEVICE`` may name a device such as ``pc-ups@127.0.0.1``. Without
    it, the local portable NUT install's ``pc-ups`` name is used. If NUT is
    absent or has no devices this raises so the Windows HID fallback can run.
    """
    upsc = _find_upsc()
    if not upsc:
        raise RuntimeError("upsc not found")

    device = os.getenv("UPS_NUT_DEVICE", "").strip()
    if not device:
        listed = subprocess.run(
            [upsc, "-l"],
            check=False,
            capture_output=True,
            text=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=_UPSC_TIMEOUT_S,
            creationflags=NO_WINDOW,
        )
        if listed.returncode == 0:
            devices = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
            if devices:
                device = devices[0]
        if not device:
            device = "pc-ups@127.0.0.1"

    result = subprocess.run(
        # security-exempt: argv list, no shell; device is the operator's UPS_NUT_DEVICE or upsc's own listing
        [upsc, device],
        check=False,
        capture_output=True,
        text=True,
        encoding=console_encoding(),
        errors="replace",
        timeout=_UPSC_TIMEOUT_S,
        creationflags=NO_WINDOW,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "upsc failed").strip())

    values: Dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        values[key.strip()] = raw.strip()

    charge = optional_float(values.get("battery.charge"))
    runtime = _to_int(values.get("battery.runtime"))
    return _state_from_nut_values(
        source="nut",
        name=device,
        values=values,
        charge=charge,
        runtime=runtime,
    )


def _read_nut_direct() -> UpsState:
    driver = _find_usbhid_ups()
    if not driver:
        raise RuntimeError("usbhid-ups not found")
    env = os.environ.copy()
    if _PORTABLE_NUT_ROOT.exists():
        env["PATH"] = f"{_PORTABLE_NUT_ROOT / 'bin'};{_PORTABLE_NUT_ROOT / 'sbin'};" + env.get("PATH", "")
        env.setdefault("NUT_CONFPATH", str(_PORTABLE_NUT_ROOT / "etc"))
    env.setdefault(
        "NUT_STATEPATH",
        str((Path(__file__).resolve().parents[2] / "_local" / "nut" / "nut-2.8.5" / "state").resolve()),
    )
    result = subprocess.run(
        [
            driver,
            "-s",
            "pc-ups",
            "-x",
            "port=auto",
            "-x",
            "vendorid=051d",
            "-x",
            "winhid",
            "-x",
            "pollonly",
            "-x",
            f"lowbatt={_LOW_CHARGE_PCT}",
            "-d",
            "1",
        ],
        check=False,
        capture_output=True,
        text=True,
        encoding=console_encoding(),
        errors="replace",
        timeout=_USBHID_TIMEOUT_S,
        env=env,
        creationflags=NO_WINDOW,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "usbhid-ups failed").strip())
    values: Dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        values[key.strip()] = raw.strip()
    if not values:
        raise RuntimeError("usbhid-ups returned no UPS variables")
    charge = optional_float(values.get("battery.charge"))
    runtime = _to_int(values.get("battery.runtime"))
    return _state_from_nut_values(
        source="nut_direct",
        name="pc-ups",
        values=values,
        charge=charge,
        runtime=runtime,
    )


def _state_from_nut_values(
    *,
    source: str,
    name: str,
    values: Dict[str, str],
    charge: Optional[float],
    runtime: Optional[int],
) -> UpsState:
    flags = set((values.get("ups.status") or "").split())
    mains_online = True if "OL" in flags else False if "OB" in flags else None
    raw_replace_battery = True if "RB" in flags else False if flags else None
    replace_battery = (
        False
        if raw_replace_battery
        and _is_contradictory_battery_alarm("replace battery", charge, runtime)
        else raw_replace_battery
    )
    status = _status_from_nut(flags, mains_online)
    alarms = _nut_alarms(values, flags, replace_battery, charge, runtime, mains_online)

    return UpsState(
        available=True,
        source=source,
        name=name,
        model=_clean_text(values.get("ups.model")),
        manufacturer=_clean_text(values.get("ups.mfr")),
        serial=_clean_text(values.get("ups.serial")),
        status=status,
        mains_online=mains_online,
        battery_charge_pct=charge,
        runtime_seconds=runtime,
        load_pct=optional_float(values.get("ups.load")),
        load_w=_load_w(values),
        input_voltage_v=optional_float(values.get("input.voltage")),
        output_voltage_v=optional_float(values.get("output.voltage")),
        battery_voltage_v=optional_float(values.get("battery.voltage")),
        nominal_power_w=optional_float(values.get("ups.realpower.nominal")),
        nominal_va=optional_float(values.get("ups.power.nominal")),
        replace_battery=replace_battery,
        alarms=alarms,
        updated_at=_now(),
    )


def _find_upsc() -> Optional[str]:
    found = shutil.which("upsc")
    if found:
        return found
    if _PORTABLE_NUT_UPSC.exists():
        return str(_PORTABLE_NUT_UPSC)
    return None


def _find_usbhid_ups() -> Optional[str]:
    found = shutil.which("usbhid-ups")
    if found:
        return found
    if _PORTABLE_NUT_USBHID.exists():
        return str(_PORTABLE_NUT_USBHID)
    return None


def _status_from_nut(flags: Iterable[str], mains_online: Optional[bool]) -> str:
    flags = set(flags)
    if "OB" in flags:
        return "on_battery"
    if "OL" in flags and "CHRG" in flags:
        return "charging"
    if "OL" in flags:
        return "online"
    if "LB" in flags:
        return "low_battery"
    return "online" if mains_online is True else "unknown"


def _load_w(values: Dict[str, str]) -> Optional[float]:
    direct = optional_float(values.get("ups.realpower"))
    if direct is not None:
        return direct
    pct = optional_float(values.get("ups.load"))
    nominal = optional_float(values.get("ups.realpower.nominal"))
    if pct is None or nominal is None:
        return None
    return round(nominal * pct / 100.0, 1)


def _nut_alarms(
    values: Dict[str, str],
    flags: set[str],
    replace_battery: Optional[bool],
    charge_pct: Optional[float],
    runtime_seconds: Optional[int],
    mains_online: Optional[bool],
) -> Tuple[str, ...]:
    raw_alarm = _clean_text(values.get("ups.alarm"))
    alarms = []
    if raw_alarm and not _is_contradictory_battery_alarm(raw_alarm, charge_pct, runtime_seconds):
        alarms.append(raw_alarm)
    if replace_battery and not _is_contradictory_battery_alarm("replace battery", charge_pct, runtime_seconds):
        alarms.append("Replace battery")
    if "LB" in flags and mains_online is False:
        alarms.append("Low battery")
    if charge_pct is not None and charge_pct <= _LOW_CHARGE_PCT:
        alarms.append(f"Charge below {_LOW_CHARGE_PCT}%")
    return tuple(dict.fromkeys(alarms))


def _is_contradictory_battery_alarm(
    alarm: str,
    charge_pct: Optional[float],
    runtime_seconds: Optional[int],
) -> bool:
    text = alarm.lower()
    if "battery" not in text and "replace" not in text:
        return False
    return (
        charge_pct is not None
        and charge_pct > _LOW_CHARGE_PCT
        and runtime_seconds is not None
        and runtime_seconds > 0
    )


def _read_windows_battery() -> UpsState:
    powershell = shutil.which("powershell.exe") or (
        "C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    script = (
        "Get-CimInstance -ClassName Win32_Battery | "
        "Select-Object Name,DeviceID,Caption,Description,BatteryStatus,"
        "EstimatedChargeRemaining,EstimatedRunTime,DesignVoltage,Status | "
        "ConvertTo-Json -Depth 3"
    )
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
        check=False,
        capture_output=True,
        text=True,
        encoding=console_encoding(),
        errors="replace",
        timeout=_WIN32_BATTERY_TIMEOUT_S,
        creationflags=NO_WINDOW,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "Win32_Battery failed").strip())
    raw = result.stdout.strip()
    if not raw:
        return UpsState(
            available=False,
            source="windows_battery",
            error="No USB HID UPS battery was reported by Windows.",
            updated_at=_now(),
        )

    payload = json.loads(raw)
    items = payload if isinstance(payload, list) else [payload]
    batteries = [item for item in items if isinstance(item, dict)]
    if not batteries:
        return UpsState(
            available=False,
            source="windows_battery",
            error="No USB HID UPS battery was reported by Windows.",
            updated_at=_now(),
        )
    info = _choose_windows_battery(batteries)
    status_code = _to_int(info.get("BatteryStatus"))
    charge = optional_float(info.get("EstimatedChargeRemaining"))
    runtime = _runtime_seconds(info.get("EstimatedRunTime"))
    voltage = optional_float(info.get("DesignVoltage"))
    if voltage is not None and voltage > 1000:
        voltage = round(voltage / 1000.0, 2)
    mains_online = _mains_from_windows_status(status_code)

    return UpsState(
        available=True,
        source="windows_battery",
        name=_clean_text(info.get("Name") or info.get("Caption") or "USB UPS"),
        model=_clean_text(info.get("Description")),
        status=_status_from_windows(status_code),
        mains_online=mains_online,
        battery_charge_pct=charge,
        runtime_seconds=runtime,
        battery_voltage_v=voltage,
        alarms=_windows_alarms(status_code, charge),
        updated_at=_now(),
    )


def _choose_windows_battery(items: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    def score(item: Dict[str, Any]) -> int:
        text = " ".join(str(item.get(k) or "") for k in ("Name", "DeviceID", "Caption", "Description"))
        lowered = text.lower()
        return int("ups" in lowered) + int("uninterruptible" in lowered)

    return sorted(items, key=score, reverse=True)[0]


def _runtime_seconds(value: object) -> Optional[int]:
    minutes = _to_int(value)
    if minutes is None or minutes < 0 or minutes in _UNKNOWN_RUNTIME_MINUTES:
        return None
    return minutes * 60


def _mains_from_windows_status(status_code: Optional[int]) -> Optional[bool]:
    if status_code in {1, 4, 5}:
        return False
    if status_code in {2, 3, 6, 7, 8, 9, 11}:
        return True
    return None


def _status_from_windows(status_code: Optional[int]) -> str:
    return {
        1: "on_battery",
        2: "online",
        3: "full",
        4: "low_battery",
        5: "critical",
        6: "charging",
        7: "charging",
        8: "low_battery_charging",
        9: "critical_charging",
        10: "unknown",
        11: "partly_charged",
    }.get(status_code or 0, "unknown")


def _windows_alarms(
    status_code: Optional[int], charge_pct: Optional[float]
) -> Tuple[str, ...]:
    alarms = []
    if status_code in {4, 8}:
        alarms.append("Low battery")
    if status_code in {5, 9}:
        alarms.append("Critical battery")
    if charge_pct is not None and charge_pct <= _LOW_CHARGE_PCT:
        alarms.append(f"Charge below {_LOW_CHARGE_PCT}%")
    return tuple(dict.fromkeys(alarms))

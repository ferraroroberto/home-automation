"""Background contracted-power monitor: warn before the meter trips the supply.

Reads the live grid import from the shared energy snapshot about every 10 s,
feeds :class:`src.energy.meters.contracted_power.OverloadTracker`, and on the
tracker's warning sends two independent alerts:

1. a Telegram message through the alarm notifier (the same path the UPS
   alerts use);
2. a short Spanish announcement on every online voice satellite, through
   :meth:`src.voice.ha_client.HomeAssistantClient.announce` (which refuses
   under the actuation guard).

A failure on one channel never blocks the other, and every outcome is written
to the ``power`` activity log next to the episode's start and end, so the app
log shows the whole episode. The trip curve and its sources are in
``docs/energy/contracted-power.md``.

An automation engine: started only in the process that owns the write-side
loops (``server.py``), and gated by ``CONTRACTED_POWER_MONITOR_ENABLED``
(default on).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp
from dotenv import load_dotenv

from app.webapp import read_snapshot
from app.webapp._env import _env_bool, _env_int
from app.webapp._task_loop import run_loop
from app.webapp.power_notify import _send_with_retry
from src.activity_log import append_activity
from src.energy.billing.tariff import load_tariff
from src.energy.meters.contracted_power import (
    ContractedPowerAlertPrefs,
    OverloadTracker,
    OverloadUpdate,
    load_alert_prefs,
)
from src.energy.solar.huawei_client import fetch_energy_state
from src.notify import Notifier, NotifierError
from src.notify_config import build_alarm_notifier
from src.pools import BACKGROUND, run_in
from src.safe_files.safe_redact import redact
from src.voice.ha_client import HomeAssistantClient

logger = logging.getLogger(__name__)

# The energy snapshot refreshes at most every 10 s (its max_age_s); polling
# faster reads the same value, slower loses resolution on the 20 s top band.
DEFAULT_POLL_INTERVAL_S = 10

_OFFLINE_STATES = {"unknown", "unavailable"}


def _minutes(seconds: float) -> int:
    """Whole minutes, at least 1, for a spoken or written countdown."""
    return max(1, int(round(seconds / 60.0)))


def _kw(watts: float) -> str:
    return f"{watts / 1000.0:.1f}"


def compose_telegram(update: OverloadUpdate) -> str:
    """The Telegram warning text."""
    return (
        f"⚡ Power {_kw(update.import_w)} kW is over the contracted {_kw(update.contracted_w)} kW "
        f"for {_minutes(update.over_s)} min. The meter trips in about "
        f"{_minutes(update.remaining_s or 0.0)} min. Reduce load now."
    )


def compose_voice(update: OverloadUpdate) -> str:
    """The spoken warning, in the household's language (Spanish)."""
    minutes = _minutes(update.remaining_s or 0.0)
    unit = "minuto" if minutes == 1 else "minutos"
    return (
        f"Reduce el consumo ya: quedan menos de {minutes} {unit} "
        "para que salte el contador."
    )


async def _announce_on_satellites(text: str) -> List[str]:
    """Announce ``text`` on every online Assist satellite; return their entity ids."""
    async with aiohttp.ClientSession() as session:
        client = HomeAssistantClient(session)
        states = await client.states()
        targets = [
            str(row.get("entity_id"))
            for row in states
            if isinstance(row, dict)
            and str(row.get("entity_id") or "").startswith("assist_satellite.")
            and str(row.get("state") or "unknown") not in _OFFLINE_STATES
        ]
        if not targets:
            raise RuntimeError("no online voice satellite")
        for entity_id in targets:
            await client.announce(entity_id, text)
        return targets


@dataclass
class AlertChannels:
    """The two delivery seams; tests replace both."""

    notifier_factory: Callable[[], Optional[Notifier]] = build_alarm_notifier
    announce: Callable[[str], Awaitable[List[str]]] = _announce_on_satellites


async def _send_telegram(update: OverloadUpdate, channels: AlertChannels) -> Dict[str, Any]:
    notifier = channels.notifier_factory()
    if notifier is None:
        return {"outcome": "skipped", "detail": "Telegram not configured"}
    try:
        await run_in(BACKGROUND, _send_with_retry, notifier, compose_telegram(update))
    except NotifierError as exc:
        logger.warning("⚠️ Contracted-power Telegram alert failed: %s", exc)
        return {"outcome": "error", "detail": redact(exc)}
    return {"outcome": "ok"}


async def _send_voice(update: OverloadUpdate, channels: AlertChannels) -> Dict[str, Any]:
    try:
        targets = await channels.announce(compose_voice(update))
    except Exception as exc:  # noqa: BLE001 — one channel must never block the other
        logger.warning("⚠️ Contracted-power voice alert failed: %s", exc)
        return {"outcome": "error", "detail": redact(exc) or type(exc).__name__}
    return {"outcome": "ok", "satellites": len(targets)}


def _episode_fields(update: OverloadUpdate) -> Dict[str, Any]:
    return {
        "import_w": round(update.import_w),
        "contracted_w": round(update.contracted_w),
        "over_s": round(update.over_s),
        "used_pct": round(update.used_fraction * 100),
    }


async def send_alerts(
    update: OverloadUpdate, prefs: ContractedPowerAlertPrefs, channels: AlertChannels
) -> None:
    """Send the warning on each enabled channel at once and log each outcome."""
    jobs: Dict[str, Awaitable[Dict[str, Any]]] = {}
    if prefs.telegram:
        jobs["telegram"] = _send_telegram(update, channels)
    if prefs.voice:
        jobs["voice"] = _send_voice(update, channels)
    results = await asyncio.gather(*jobs.values())
    for channel, result in zip(jobs.keys(), results):
        append_activity(
            "power",
            {
                "event": "contracted_power_alert",
                "channel": channel,
                **result,
                **_episode_fields(update),
                "remaining_s": round(update.remaining_s or 0.0),
            },
        )
        logger.info("⚡ Contracted-power alert via %s: %s", channel, result.get("outcome"))
    if not jobs:
        logger.info("⚡ Contracted-power warning reached, but both alert channels are off")


@dataclass
class _MonitorState:
    tracker: OverloadTracker = field(default_factory=OverloadTracker)


async def tick(
    state: _MonitorState,
    *,
    clock: Callable[[], float] = time.monotonic,
    prefs_loader: Callable[[], ContractedPowerAlertPrefs] = load_alert_prefs,
    contracted_kw_loader: Callable[[], Optional[float]] = lambda: load_tariff().contracted_power_kw(),
    channels: Optional[AlertChannels] = None,
) -> None:
    """Read the live import once and act on what the tracker reports."""
    prefs = prefs_loader()
    contracted_kw = contracted_kw_loader()
    if not prefs.enabled or not contracted_kw:
        state.tracker = OverloadTracker()
        return

    energy = await read_snapshot.read_fresh("energy", fetch_energy_state)
    if energy is None or energy.grid_import_w is None:
        return

    update = state.tracker.update(
        clock(), float(energy.grid_import_w), contracted_kw * 1000.0, prefs.warn_fraction
    )
    if update.event == "start":
        append_activity("power", {"event": "contracted_power_over", **_episode_fields(update)})
        logger.info(
            "⚡ Import %s kW is over the contracted %s kW", _kw(update.import_w), _kw(update.contracted_w)
        )
    elif update.event == "end":
        append_activity(
            "power",
            {"event": "contracted_power_back_under", **_episode_fields(update), "peak_w": round(update.peak_w)},
        )
        logger.info("⚡ Import back under the contracted power after %ds", round(update.over_s))
    elif update.event == "warn":
        append_activity(
            "power",
            {"event": "contracted_power_warning", **_episode_fields(update),
             "remaining_s": round(update.remaining_s or 0.0)},
        )
        await send_alerts(update, prefs, channels or AlertChannels())


async def _run(interval_s: int) -> None:
    state = _MonitorState()
    await run_loop(
        lambda: tick(state),
        interval_s,
        logger=logger,
        name="Contracted-power monitor",
        start_msg="⚡ Contracted-power monitor started (poll %ds)" % interval_s,
        tick_fail_msg="⚠️ Contracted-power monitor tick failed: %s",
    )


def start_contracted_power_monitor() -> Optional[asyncio.Task]:
    """Start the contracted-power monitor task if enabled."""
    load_dotenv(override=True)
    if not _env_bool("CONTRACTED_POWER_MONITOR_ENABLED", True):
        logger.info("ℹ️ Contracted-power monitor disabled (CONTRACTED_POWER_MONITOR_ENABLED)")
        return None
    interval_s = max(5, _env_int("CONTRACTED_POWER_POLL_INTERVAL_S", DEFAULT_POLL_INTERVAL_S))
    return asyncio.create_task(_run(interval_s), name="contracted-power-monitor")

"""Contracted-power overload warning: curve, tracker, prefs and monitor.

The tracker runs on a fake clock; the monitor's two channels (Telegram and the
voice announcement) are injected fakes, so nothing is sent anywhere. The
energy snapshot read is replaced with a scripted series of import readings.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import List, Optional

import pytest

import app.webapp.contracted_power_monitor as CPM
from app.webapp import power_notify, read_snapshot
from src import activity_log
from src.energy.billing.tariff import load_tariff, save_contracted_power_kw
from src.energy.meters.contracted_power import (
    MAX_READING_GAP_S,
    ContractedPowerAlertPrefs,
    OverloadTracker,
    load_alert_prefs,
    save_alert_prefs,
    trip_seconds,
)
from src.energy.solar.huawei_client import EnergyState
from src.notify import NotifierError

CONTRACTED_W = 4600.0


def _events(tracker: OverloadTracker, series, warn_fraction: float = 0.5) -> List[Optional[str]]:
    """Feed ``(t, import_w)`` readings; return each reading's event."""
    return [tracker.update(t, w, CONTRACTED_W, warn_fraction).event for t, w in series]


# ------------------------------------------------------------------ curve


def test_curve_is_none_at_or_under_the_limit_and_shrinks_with_overload() -> None:
    assert trip_seconds(0.5) is None
    assert trip_seconds(1.0) is None
    times = [trip_seconds(r) for r in (1.05, 1.3, 1.8, 2.5)]
    assert times == sorted(times, reverse=True)
    assert times[-1] == 20.0


# ---------------------------------------------------------------- tracker


def test_one_warning_at_the_warning_point_then_reset_after_the_load_drops() -> None:
    tracker = OverloadTracker()
    watts = CONTRACTED_W * 1.3  # the 10 min band: warn at 50 % = 300 s
    series = [(t, watts) for t in range(0, 600, 10)]
    events = _events(tracker, series)

    assert events[0] == "start"
    assert events.count("warn") == 1
    assert series[events.index("warn")][0] == 300
    # The load drops: the episode ends and the tracker is clean again.
    assert tracker.update(600, 1000.0, CONTRACTED_W, 0.5).event == "end"
    assert not tracker.in_episode

    # A second episode warns again, exactly once.
    again = _events(tracker, [(t, watts) for t in range(700, 1100, 10)])
    assert again[0] == "start"
    assert again.count("warn") == 1


def test_never_fires_below_the_limit() -> None:
    tracker = OverloadTracker()
    series = [(t, CONTRACTED_W * 0.99) for t in range(0, 7200, 10)]
    assert set(_events(tracker, series)) == {None}
    assert not tracker.in_episode


def test_heavier_overload_warns_sooner() -> None:
    tracker = OverloadTracker()
    events = _events(tracker, [(t, CONTRACTED_W * 2.5) for t in range(0, 60, 5)])
    # 20 s allowance, warn at 50 % → 10 s in.
    assert events.index("warn") == 2


def test_a_reading_gap_is_capped_so_a_stale_read_cannot_warn() -> None:
    tracker = OverloadTracker()
    tracker.update(0, CONTRACTED_W * 1.3, CONTRACTED_W, 0.5)
    update = tracker.update(10_000, CONTRACTED_W * 1.3, CONTRACTED_W, 0.5)
    assert update.event is None
    assert update.used_fraction == pytest.approx(MAX_READING_GAP_S / 600.0)


def test_remaining_time_counts_down() -> None:
    tracker = OverloadTracker()
    tracker.update(0, CONTRACTED_W * 1.3, CONTRACTED_W, 0.5)
    update = tracker.update(120, CONTRACTED_W * 1.3, CONTRACTED_W, 0.5)
    # Only 60 s of the 120 s gap counts (the gap cap), against a 600 s allowance.
    assert update.remaining_s == pytest.approx(540.0)


# ------------------------------------------------------------------ prefs


def test_prefs_round_trip_and_clamp(tmp_path: Path) -> None:
    path = tmp_path / "alert.json"
    assert load_alert_prefs(path) == ContractedPowerAlertPrefs()
    save_alert_prefs(ContractedPowerAlertPrefs(enabled=False, warn_fraction=0.7, voice=False), path)
    assert load_alert_prefs(path) == ContractedPowerAlertPrefs(
        enabled=False, warn_fraction=0.7, telegram=True, voice=False
    )
    path.write_text(json.dumps({"warn_fraction": 5}), encoding="utf-8")
    assert load_alert_prefs(path).warn_fraction == 0.9


def test_contracted_power_lives_in_the_tariff(tmp_path: Path) -> None:
    path = tmp_path / "tariff.json"
    path.write_text(
        json.dumps({"periods": {"P1": {"price_eur_kwh": 0.2}}, "fixed": {"meter_rental_eur_day": 0.03}}),
        encoding="utf-8",
    )
    assert load_tariff(path).contracted_power_kw() is None
    tariff = save_contracted_power_kw(5.75, path)
    assert tariff.contracted_power_kw() == 5.75
    # The rest of the fixed block survives.
    assert json.loads(path.read_text(encoding="utf-8"))["fixed"]["meter_rental_eur_day"] == 0.03
    with pytest.raises(ValueError):
        save_contracted_power_kw(0, path)
    with pytest.raises(ValueError):
        save_contracted_power_kw(3.0, tmp_path / "absent.json")


# ---------------------------------------------------------------- monitor


class FakeNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.sent: List[str] = []
        self.fail = fail

    def send_text(self, text: str) -> None:
        if self.fail:
            raise NotifierError("boom")
        self.sent.append(text)


class FakeAnnouncer:
    def __init__(self, fail: bool = False) -> None:
        self.spoken: List[str] = []
        self.fail = fail

    async def __call__(self, text: str) -> List[str]:
        if self.fail:
            raise RuntimeError("satellite offline")
        self.spoken.append(text)
        return ["assist_satellite.test"]


def _run_series(monkeypatch, tmp_path, series, notifier, announcer, prefs=None) -> List[dict]:
    """Drive ``tick`` over ``(t, import_w)`` readings; return the power activity log."""
    monkeypatch.setattr(activity_log, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(power_notify, "_SEND_RETRY_DELAYS_S", ())
    now = [0.0]
    reading = [EnergyState()]

    async def fake_read_fresh(_name, _fetch):
        return reading[0]

    monkeypatch.setattr(read_snapshot, "read_fresh", fake_read_fresh)
    channels = CPM.AlertChannels(notifier_factory=lambda: notifier, announce=announcer)
    state = CPM._MonitorState()

    async def drive() -> None:
        for t, watts in series:
            now[0] = t
            reading[0] = EnergyState(grid_import_w=watts)
            await CPM.tick(
                state,
                clock=lambda: now[0],
                prefs_loader=lambda: prefs or ContractedPowerAlertPrefs(),
                contracted_kw_loader=lambda: CONTRACTED_W / 1000.0,
                channels=channels,
            )

    asyncio.run(drive())
    log = tmp_path / "power.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _overload_then_recover() -> list:
    over = [(t, CONTRACTED_W * 1.3) for t in range(0, 400, 10)]
    return over + [(400, 1000.0)]


def test_monitor_sends_both_alerts_once_and_logs_the_episode(monkeypatch, tmp_path) -> None:
    notifier, announcer = FakeNotifier(), FakeAnnouncer()
    records = _run_series(monkeypatch, tmp_path, _overload_then_recover(), notifier, announcer)

    assert len(notifier.sent) == 1 and len(announcer.spoken) == 1
    assert "over the contracted 4.6 kW" in notifier.sent[0]
    assert "Reduce load now" in notifier.sent[0]
    assert "salte el contador" in announcer.spoken[0]
    events = [r["event"] for r in records]
    assert events == [
        "contracted_power_over",
        "contracted_power_warning",
        "contracted_power_alert",
        "contracted_power_alert",
        "contracted_power_back_under",
    ]
    outcomes = {r["channel"]: r["outcome"] for r in records if r["event"] == "contracted_power_alert"}
    assert outcomes == {"telegram": "ok", "voice": "ok"}


def test_one_failing_channel_does_not_block_the_other(monkeypatch, tmp_path) -> None:
    notifier, announcer = FakeNotifier(fail=True), FakeAnnouncer()
    records = _run_series(monkeypatch, tmp_path, _overload_then_recover(), notifier, announcer)
    outcomes = {r["channel"]: r["outcome"] for r in records if r["event"] == "contracted_power_alert"}
    assert outcomes == {"telegram": "error", "voice": "ok"}
    assert len(announcer.spoken) == 1

    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    notifier, announcer = FakeNotifier(), FakeAnnouncer(fail=True)
    records = _run_series(monkeypatch, tmp2, _overload_then_recover(), notifier, announcer)
    outcomes = {r["channel"]: r["outcome"] for r in records if r["event"] == "contracted_power_alert"}
    assert outcomes == {"telegram": "ok", "voice": "error"}
    assert len(notifier.sent) == 1


def test_channel_switches_and_master_switch(monkeypatch, tmp_path) -> None:
    notifier, announcer = FakeNotifier(), FakeAnnouncer()
    prefs = ContractedPowerAlertPrefs(voice=False)
    _run_series(monkeypatch, tmp_path, _overload_then_recover(), notifier, announcer, prefs)
    assert len(notifier.sent) == 1 and announcer.spoken == []

    off = tmp_path / "off"
    off.mkdir()
    notifier, announcer = FakeNotifier(), FakeAnnouncer()
    records = _run_series(
        monkeypatch, off, _overload_then_recover(), notifier, announcer,
        ContractedPowerAlertPrefs(enabled=False),
    )
    assert records == [] and notifier.sent == [] and announcer.spoken == []


def test_real_announce_path_is_refused_under_the_actuation_guard(monkeypatch) -> None:
    """The default voice channel reaches HomeAssistantClient.announce, which the guard refuses."""
    from src.devices.actuation_guard import ActuationBlocked, actuation_blocked
    from src.voice import ha_client

    assert actuation_blocked()

    async def fake_states(self):
        return [{"entity_id": "assist_satellite.test", "state": "idle"}]

    monkeypatch.setattr(ha_client.HomeAssistantClient, "states", fake_states)
    monkeypatch.setattr(
        ha_client, "load_config", lambda: ha_client.HaConfig(base_url="http://ha.invalid", token="t")
    )
    with pytest.raises(ActuationBlocked):
        asyncio.run(CPM._announce_on_satellites("prueba"))

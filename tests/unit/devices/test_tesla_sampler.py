"""Tesla sampler: sleep-friendly cadence; an asleep car stores nothing."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.webapp import tesla_sampler as ts
from src.devices.car import tesla_budget as tb
from src.devices.car import tesla_history as th
from src.devices.car.tesla_client import TeslaPosition, TeslaReading, TeslaSample
from src.devices.car.tesla_settings import save_tesla_settings
from src.local_time import HOME_TZ

CONFIG = ts.TeslaSamplerConfig(enabled=True, active_interval_s=120, idle_interval_s=600,
                               idle_before_quiet_s=900, quiet_s=1200, settle_s=300)


def _sample(**kw) -> TeslaSample:
    base = dict(ts=1, battery_pct=60.0, range_km=300.0, charging_state="Disconnected",
                charger_power_kw=0.0, charge_energy_added_kwh=0.0, odometer_km=100.0,
                shift_state=None, speed_kmh=None, at_home=True)
    base.update(kw)
    return TeslaSample(**base)


def test_cadence_fast_while_active_slow_while_idle() -> None:
    state = ts.CadenceState()
    assert ts.read_due(state, CONFIG, 0)
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0)), 0)
    assert not ts.read_due(state, CONFIG, 119) and ts.read_due(state, CONFIG, 120)
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 400)  # past the settle window
    assert not ts.read_due(state, CONFIG, 900) and ts.read_due(state, CONFIG, 1000)


def test_reads_stay_fast_for_the_settle_window_after_a_drive() -> None:
    state = ts.CadenceState()
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0)), 0)
    # Parked inside the window: the next read still comes at the driving interval.
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 120)
    assert state.active and ts.read_due(state, CONFIG, 240)
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 240)
    assert state.active
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 360)  # window over
    assert not state.active and not ts.read_due(state, CONFIG, 900)
    # A car that falls asleep ends the window at once.
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0)), 1000)
    ts.note_reading(state, CONFIG, TeslaReading("asleep"), 1120)
    assert not state.active and state.settle_until == 0.0


def test_the_settle_window_keeps_the_month_under_the_budget(monkeypatch) -> None:
    """The documented month with the settle window still clears the guard at the defaults.

    Each day: three half-hour drives, each followed by the settle window, one
    five-hour charge every fourth day, and the car asleep the rest.
    """
    config = _default_config(monkeypatch)
    driving = TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0))
    parked = TeslaReading("online", _sample())
    charging = TeslaReading("online", _sample(charging_state="Charging"))
    asleep = TeslaReading("asleep")

    def car_at(day: int, t: int) -> TeslaReading:
        for start in (8 * 3600, 13 * 3600, 18 * 3600):
            if start <= t < start + 1800:
                return driving
            if start + 1800 <= t < start + 1800 + config.settle_s + 600:
                return parked
        return charging if day % 4 == 0 and 22 * 3600 <= t < 27 * 3600 else asleep

    state, requests = ts.CadenceState(), 0
    for day in range(7):
        for t in range(0, 86400, ts._LOOP_TICK_S):
            now = day * 86400 + t
            if not ts.read_due(state, config, now):
                continue
            reading = car_at(day, t)
            # Active reads go straight to the data; any other read asks for the state first.
            requests += 1 if state.active else (2 if reading.awake else 1)
            ts.note_reading(state, config, reading, now)
    now = datetime(2026, 6, 8, tzinfo=HOME_TZ)
    usage = tb.Usage(today=0, month=requests, recent=requests, recent_since=now.timestamp() - 7 * 86400)
    status = tb.evaluate(save_tesla_settings({"enabled": True}), usage, now)
    assert status.guard is tb.GuardState.CLEAR
    assert status.projected_requests < status.budget_requests


def _default_config(monkeypatch) -> ts.TeslaSamplerConfig:
    """The shipped cadence, with no override from this machine's ``.env``."""
    for key in ("IDLE_BEFORE_QUIET_S", "QUIET_S", "SETTLE_S"):
        monkeypatch.delenv(f"TESLA_{key}", raising=False)
    monkeypatch.setattr(ts, "load_dotenv", lambda **kw: None)
    return ts.load_sampler_config()


@pytest.mark.parametrize(("reading", "interval_s"), [
    pytest.param(TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0)), 240, id="driving"),
    pytest.param(TeslaReading("online", _sample(charging_state="Charging")), 240, id="charging"),
    pytest.param(TeslaReading("online", _sample()), 1800, id="online-idle"),
    pytest.param(TeslaReading("asleep"), 1800, id="asleep"),
    pytest.param(TeslaReading("offline"), 1800, id="offline"),
])
def test_default_interval_per_state(tmp_path, monkeypatch, reading, interval_s) -> None:
    """The loop's own ticks, on a fake clock, read the car at the budgeted interval."""
    monkeypatch.setattr(th, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
    th.init_db()
    _default_config(monkeypatch)
    save_tesla_settings({"enabled": True})
    clock = {"now": 0.0}
    monkeypatch.setattr(ts, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    reads: list[float] = []

    async def fake_read(*, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        reads.append(clock["now"])
        return reading

    monkeypatch.setattr(ts.tesla_client, "read_vehicle", fake_read)

    async def run() -> None:
        state = ts.CadenceState()
        while clock["now"] <= 3 * interval_s:
            await ts._tick(state)
            clock["now"] += ts._LOOP_TICK_S

    asyncio.run(run())
    assert reads == [0, interval_s, 2 * interval_s, 3 * interval_s]


def test_env_example_shows_the_default_cadence(monkeypatch) -> None:
    text = (Path(__file__).resolve().parents[3] / ".env.example").read_text(encoding="utf-8")
    shown = {k: int(v) for k, v in re.findall(r"^# TESLA_(\w+_S)=(\d+)$", text, re.MULTILINE)}
    config = _default_config(monkeypatch)
    assert shown == {
        "ACTIVE_INTERVAL_S": config.active_interval_s,
        "IDLE_INTERVAL_S": config.idle_interval_s,
        "IDLE_BEFORE_QUIET_S": config.idle_before_quiet_s,
        "QUIET_S": config.quiet_s,
        "SETTLE_S": config.settle_s,
    }


def test_idle_car_gets_a_quiet_window_to_fall_asleep() -> None:
    state = ts.CadenceState()
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 0)
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 600)
    assert ts.data_allowed(state, 600)
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 1200)  # idle 1200 s >= 900
    assert not ts.data_allowed(state, 1800)
    # A state-only check in the window must not restart or re-trigger the idle clock.
    ts.note_reading(state, CONFIG, TeslaReading("online"), 1800)
    assert state.idle_since is None
    assert ts.data_allowed(state, 2400)


def test_asleep_tick_stores_nothing_and_logs_asleep(tmp_path, monkeypatch, caplog) -> None:
    db = tmp_path / "tesla.sqlite3"
    monkeypatch.setattr(th, "DEFAULT_DB_PATH", db)
    th.init_db()
    save_tesla_settings({"enabled": True})
    asked = []

    async def fake_read(*, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        asked.append(with_data)
        return TeslaReading("asleep")

    monkeypatch.setattr(ts.tesla_client, "read_vehicle", fake_read)
    with caplog.at_level(logging.INFO, logger=ts.logger.name):
        asyncio.run(ts._tick(ts.CadenceState()))

    assert asked == [True]
    latest = th.latest()
    assert latest["sample"] is None and latest["state"] == "asleep"
    assert any("asleep" in r.getMessage() for r in caplog.records)


def test_online_tick_stores_a_sample(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(th, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
    th.init_db()

    async def fake_read(*, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        now = int(time.time())
        return TeslaReading("online", _sample(ts=now), position=TeslaPosition(now, 10.5, 20.5, False))

    monkeypatch.setattr(ts.tesla_client, "read_vehicle", fake_read)
    monkeypatch.setattr(ts.trip_places, "place_label", lambda _position: "Exampleton")
    save_tesla_settings({"enabled": True})
    asyncio.run(ts._tick(ts.CadenceState()))

    with th.connect_store() as conn:
        assert conn.execute("SELECT place FROM samples").fetchone()[0] == "Exampleton"
    position = th.last_position()
    assert position is not None and (position.lat, position.lon) == (10.5, 20.5)
    # The read's position is also kept as one of the car's trail points.
    with th.connect_store() as conn:
        assert [tuple(r) for r in conn.execute("SELECT device, lat, lon FROM trail_points")] == [("car", 10.5, 20.5)]

    sample = th.latest()["sample"]
    assert sample["battery_pct"] == 60.0 and sample["range_km"] == 300.0
    assert sample["charging_state"] == "Disconnected" and sample["odometer_km"] == 100.0


class _Sampler:
    """The loop's own ticks on a fake clock, against a car that is always driving."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(th, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
        th.init_db()
        self.now = 0.0
        self.reads: list[float] = []
        self.state = ts.CadenceState()
        monkeypatch.setattr(ts, "load_dotenv", lambda **kw: None)
        monkeypatch.setattr(ts, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(ts.tesla_client, "read_vehicle", self._read)

    async def _read(self, *, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        self.reads.append(self.now)
        return TeslaReading("online", _sample(shift_state="D", speed_kmh=50.0))

    def run(self, seconds: int) -> list[float]:
        """Tick for ``seconds``; return when it read, from the start of the run."""
        self.reads, start = [], self.now
        while self.now < start + seconds:
            asyncio.run(ts._tick(self.state))
            self.now += ts._LOOP_TICK_S
        return [at - start for at in self.reads]


def test_off_by_default_and_a_saved_setting_applies_on_the_next_tick(tmp_path, monkeypatch) -> None:
    sampler = _Sampler(tmp_path, monkeypatch)
    assert sampler.run(300) == []

    save_tesla_settings({"enabled": True})
    assert sampler.run(480) == [0, 240]

    save_tesla_settings({"active_interval_s": 60})
    assert sampler.run(180) == [0, 60, 120]

    save_tesla_settings({"enabled": False})
    assert sampler.run(300) == []


def _count_requests(monkeypatch, usage: tb.Usage) -> None:
    monkeypatch.setattr(tb, "load_usage", lambda: usage)


def test_the_budget_guard_stretches_then_stops_the_ticks(tmp_path, monkeypatch, caplog) -> None:
    sampler = _Sampler(tmp_path, monkeypatch)
    save_tesla_settings({"enabled": True})
    now = datetime(2026, 6, 16, tzinfo=HOME_TZ)  # 15 of June's 30 days are left
    evaluate = tb.evaluate
    monkeypatch.setattr(tb, "evaluate", lambda settings, usage: evaluate(settings, usage, now))
    week_ago = now.timestamp() - 7 * 86400

    # 1,440 of the 4,000 requests are left for 15 days: one every 900 s.
    _count_requests(monkeypatch, tb.Usage(today=0, month=2560, recent=2000, recent_since=week_ago))
    with caplog.at_level(logging.INFO, logger=ts.logger.name):
        assert sampler.run(1800) == [0, 900]
    assert sum("budget guard: slowed" in r.getMessage() for r in caplog.records) == 1

    _count_requests(monkeypatch, tb.Usage(today=0, month=3998, recent=2000, recent_since=week_ago))
    assert sampler.run(7200) == []


def test_an_unreadable_count_reads_nothing(tmp_path, monkeypatch) -> None:
    sampler = _Sampler(tmp_path, monkeypatch)
    save_tesla_settings({"enabled": True})
    tb.DEFAULT_DB_PATH.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.DatabaseError):  # the loop shell logs it and ticks again
        sampler.run(30)
    assert sampler.reads == []

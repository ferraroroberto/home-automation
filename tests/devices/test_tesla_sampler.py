"""Tesla sampler: sleep-friendly cadence; an asleep car stores nothing."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.webapp import tesla_sampler as ts
from src.devices import tesla_history as th
from src.devices.tesla_client import TeslaReading, TeslaSample

CONFIG = ts.TeslaSamplerConfig(enabled=True, active_interval_s=120, idle_interval_s=600,
                               idle_before_quiet_s=900, quiet_s=1200)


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
    ts.note_reading(state, CONFIG, TeslaReading("online", _sample()), 120)
    assert not ts.read_due(state, CONFIG, 600) and ts.read_due(state, CONFIG, 720)


def _default_config(monkeypatch) -> ts.TeslaSamplerConfig:
    """The shipped cadence, with no override from this machine's ``.env``."""
    for key in ("ACTIVE_INTERVAL_S", "IDLE_INTERVAL_S", "IDLE_BEFORE_QUIET_S", "QUIET_S"):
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
    config = _default_config(monkeypatch)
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
            await ts._tick(config, th.TeslaHistoryConfig(), state)
            clock["now"] += ts._LOOP_TICK_S

    asyncio.run(run())
    assert reads == [0, interval_s, 2 * interval_s, 3 * interval_s]


def test_env_example_shows_the_default_cadence(monkeypatch) -> None:
    text = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    shown = {k: int(v) for k, v in re.findall(r"^# TESLA_(\w+_S)=(\d+)$", text, re.MULTILINE)}
    config = _default_config(monkeypatch)
    assert shown == {
        "ACTIVE_INTERVAL_S": config.active_interval_s,
        "IDLE_INTERVAL_S": config.idle_interval_s,
        "IDLE_BEFORE_QUIET_S": config.idle_before_quiet_s,
        "QUIET_S": config.quiet_s,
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
    asked = []

    async def fake_read(*, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        asked.append(with_data)
        return TeslaReading("asleep")

    monkeypatch.setattr(ts.tesla_client, "read_vehicle", fake_read)
    with caplog.at_level(logging.INFO, logger=ts.logger.name):
        asyncio.run(ts._tick(CONFIG, th.TeslaHistoryConfig(), ts.CadenceState()))

    assert asked == [True]
    latest = th.latest()
    assert latest["sample"] is None and latest["state"] == "asleep"
    assert any("asleep" in r.getMessage() for r in caplog.records)


def test_online_tick_stores_a_sample(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(th, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
    th.init_db()

    async def fake_read(*, with_data: bool = True, known_awake: bool = False) -> TeslaReading:
        return TeslaReading("online", _sample(ts=int(time.time())))

    monkeypatch.setattr(ts.tesla_client, "read_vehicle", fake_read)
    asyncio.run(ts._tick(CONFIG, th.TeslaHistoryConfig(), ts.CadenceState()))

    sample = th.latest()["sample"]
    assert sample["battery_pct"] == 60.0 and sample["range_km"] == 300.0
    assert sample["charging_state"] == "Disconnected" and sample["odometer_km"] == 100.0


def test_disabled_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("TESLA_SAMPLER_ENABLED", raising=False)
    monkeypatch.setattr(ts, "load_dotenv", lambda **kw: None)
    monkeypatch.setattr(th, "DEFAULT_DB_PATH", tmp_path / "tesla.sqlite3")
    assert ts.start_tesla_sampler() is None

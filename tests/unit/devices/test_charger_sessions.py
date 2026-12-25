"""Home charging sessions from the charger, and how they replace the car's own."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pytest

from app.webapp import charger_sampler
from src.devices.car import tesla_history
from src.devices.car.charger_client import ChargerReading, parse_reading
from src.devices.car.charger_sessions import SessionTracker, record_reading
from src.devices.car.tesla_client import TeslaSample
from tests.unit.devices import _fake_charger
from tests.unit.devices._fake_charger import IDLE

_T0 = 1_760_000_000


def _reading(minute: int, state: int, kwh: float = 0.0, watts: float = 0.0, seconds: int = 0) -> ChargerReading:
    body = {**IDLE, "ChargeState": state, "ChargeEnergy": kwh, "ChargePower": watts, "ChargeTime": seconds}
    return parse_reading(json.dumps(body), "6", _T0 + minute * 60)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "tesla.sqlite3"
    tesla_history.init_db(path)
    return path


def _rows(path: Path) -> List[Dict[str, Any]]:
    with tesla_history.connect_store(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM charging_sessions ORDER BY start_ts")]


def _play(path: Path, *readings: ChargerReading, tracker: SessionTracker | None = None) -> None:
    tracker = tracker or SessionTracker()
    for reading in readings:
        record_reading(tracker, reading, path)


def test_one_charge_is_one_home_session_from_the_charger(store: Path) -> None:
    _play(store, _reading(0, 0), _reading(1, 1), _reading(2, 2, 0.1, 7200, 60), _reading(3, 2, 0.2, 7400, 120),
          _reading(4, 1, 0.25, 0, 130), _reading(5, 0))
    [row] = _rows(store)
    assert (row["source"], row["location"]) == ("charger", "home")
    assert (row["start_ts"], row["end_ts"]) == (_T0 + 60, _T0 + 180)
    assert (row["kwh_added"], row["peak_kw"]) == (0.25, 7.4)


def test_a_pause_stays_one_session_and_a_replug_starts_another(store: Path) -> None:
    _play(store, _reading(0, 2, 1.0, 3000), _reading(1, 1, 1.0), _reading(300, 2, 1.1, 3000),
          _reading(301, 0), _reading(302, 2, 0.1, 3000))
    first, second = _rows(store)
    assert (first["end_ts"], first["kwh_added"]) == (_T0 + 300 * 60, 1.1)
    assert (second["start_ts"], second["kwh_added"]) == (_T0 + 302 * 60, 0.1)


def test_a_counter_that_restarts_begins_a_new_session(store: Path) -> None:
    _play(store, _reading(0, 2, 9.0, 3000), _reading(1, 2, 0.1, 3000))
    assert [r["kwh_added"] for r in _rows(store)] == [9.0, 0.1]


@pytest.mark.parametrize(("minute", "kwh", "sessions"), [(5, 2.0, 1), (5, 0.5, 2), (600, 2.0, 2)])
def test_after_a_restart_a_session_goes_on_only_when_it_plausibly_is_the_same(
    store: Path, minute: int, kwh: float, sessions: int,
) -> None:
    _play(store, _reading(0, 2, 1.0, 3000))
    _play(store, _reading(minute, 2, kwh, 3000))
    assert len(_rows(store)) == sessions


def test_unknown_and_fault_states_do_not_touch_the_session(store: Path) -> None:
    _play(store, _reading(0, 2, 1.0, 3000), _reading(1, 9), _reading(2, 4), _reading(3, 2, 1.2, 3000))
    [row] = _rows(store)
    assert row["kwh_added"] == 1.2


def _car(minute: int, state: str, kwh: float, pct: float, at_home: bool | None = True) -> TeslaSample:
    return TeslaSample(ts=_T0 + minute * 60, battery_pct=pct, range_km=None, charging_state=state,
                       charger_power_kw=7.0, charge_energy_added_kwh=kwh, odometer_km=1000.0,
                       shift_state=None, speed_kmh=None, at_home=at_home)


def _record_car(path: Path, *samples: TeslaSample) -> None:
    for sample in samples:
        tesla_history.record_sample(sample, path)
    tesla_history.refresh_sessions(tesla_history.TeslaHistoryConfig(), path)


def test_the_charger_replaces_the_cars_figure_for_the_same_charge(store: Path) -> None:
    _record_car(store, _car(4, "Charging", 0.5, 50), _car(60, "Complete", 9.1, 65))
    _play(store, _reading(2, 2, 0.1, 7200), _reading(58, 2, 10.0, 7200))

    [charge] = tesla_history.recent_sessions(path=store)["charging"]
    assert (charge["source"], charge["kwh_added"]) == ("charger", 10.0)
    assert (charge["start_pct"], charge["end_pct"]) == (50, 65)
    [bucket] = tesla_history.history("month", store)
    assert (bucket["charged_kwh"], bucket["charged_home_kwh"], bucket["charging_sessions"]) == (10.0, 10.0, 1)


def test_the_car_is_the_fallback_and_an_away_charge_is_kept(store: Path) -> None:
    _record_car(store, _car(0, "Charging", 0.5, 50), _car(30, "Complete", 4.0, 60))
    _record_car(store, _car(100, "Charging", 0.5, 20, at_home=False), _car(130, "Complete", 30.0, 70, at_home=False))
    _play(store, _reading(110, 2, 2.0, 7200))  # another car on the home charger meanwhile

    charges = tesla_history.recent_sessions(path=store)["charging"]
    assert [(c["source"], c["location"], c["kwh_added"]) for c in charges] == [
        ("charger", "home", 2.0), ("car", "away", 30.0), ("car", "home", 4.0),
    ]


def test_a_charger_session_does_not_hide_later_car_samples(store: Path) -> None:
    _play(store, _reading(500, 2, 5.0, 7200))
    _record_car(store, _car(0, "Charging", 0.5, 50), _car(30, "Complete", 4.0, 60))
    assert [r["source"] for r in _rows(store)] == ["car", "charger"]


def test_an_older_store_keeps_its_sessions_and_takes_the_new_key(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE charging_sessions (start_ts INTEGER PRIMARY KEY, end_ts INTEGER NOT NULL, kwh_added REAL,"
        " peak_kw REAL, start_pct REAL, end_pct REAL, location TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'car')"
    )
    conn.execute("INSERT INTO charging_sessions VALUES (?, ?, 9.1, 7.4, 50, 65, 'home', 'car')", (_T0, _T0 + 60))
    conn.commit()
    conn.close()

    tesla_history.init_db(path)
    tesla_history.init_db(path)
    _play(path, _reading(0, 2, 1.0, 3000))  # the same second as the car's row
    assert [(r["start_ts"], r["source"], r["kwh_added"]) for r in _rows(path)] == [
        (_T0, "car", 9.1), (_T0, "charger", 1.0),
    ]


def test_the_sampler_records_from_the_charger_and_nothing_without_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    path = tmp_path / "sampler.sqlite3"
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", path)
    tracker = SessionTracker()
    asyncio.run(charger_sampler._tick(tracker))
    assert not path.exists()

    fake = _fake_charger.install(monkeypatch)
    fake.data.update(ChargeState=2, ChargeEnergy=1.5, ChargePower=7000.0)
    from app.webapp.routers.car.charger import CHARGER_SNAPSHOT

    CHARGER_SNAPSHOT.reset()
    asyncio.run(charger_sampler._tick(tracker))
    [row] = _rows(path)
    assert (row["source"], row["kwh_added"]) == ("charger", 1.5)

    fake.host = None  # unreachable: nothing is recorded and nothing is raised
    CHARGER_SNAPSHOT.reset()
    asyncio.run(charger_sampler._tick(tracker))
    assert len(_rows(path)) == 1

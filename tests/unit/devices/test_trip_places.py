"""Trip place names: worked out offline, stored without coordinates. Every place here is synthetic."""

from __future__ import annotations

import gzip
import logging
import socket
import sqlite3
from dataclasses import replace
from datetime import date, datetime

import pytest

from scripts.build_localities import build
from src.devices.car import tesla_history as th
from src.devices.car import trip_places as tp
from src.devices.car.tesla_client import TeslaPosition, TeslaSample
from src.local_time import HOME_TZ
from src.presence.presence_places import PresencePlace

T0 = 1_760_000_000


@pytest.fixture(autouse=True)
def places(tmp_path, monkeypatch) -> None:
    """One saved place, a two-town list, and no network."""
    towns = tmp_path / "towns.tsv.gz"
    towns.write_bytes(gzip.compress("Exampleton\t10.0000\t20.0000\nSampleford\t10.2000\t20.0000".encode()))
    monkeypatch.setattr(tp, "LOCALITIES_PATH", towns)
    monkeypatch.setattr(tp, "load_presence_places",
                        lambda: [PresencePlace("office", "the office", 10.0, 20.0, 150.0)])

    def _refuse(*_a, **_kw):
        raise AssertionError("labelling a place opened a socket")

    monkeypatch.setattr(socket.socket, "connect", _refuse)


@pytest.mark.parametrize(("lat", "at_home", "label"), [
    (10.0, True, "Home"),
    (10.0, False, "the office"),
    (10.01, False, "Exampleton"),        # about 1 km from its centre
    (10.15, False, "near Sampleford"),   # about 5.5 km from the nearer of the two
    (50.0, False, "Away"),
    (50.0, None, None),                  # no home set: "Away" would be a guess
])
def test_place_label(lat: float, at_home, label) -> None:
    assert tp.place_label(TeslaPosition(T0, lat, 20.0, at_home)) == label


def test_an_unreadable_list_is_away_and_logs_no_position(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(tp, "LOCALITIES_PATH", tmp_path / "missing.gz")
    with caplog.at_level(logging.DEBUG):
        assert tp.place_label(TeslaPosition(T0, 12.3456, 20.0, False)) == "Away"
    assert "town list could not be read" in caplog.text and "12.34" not in caplog.text


def test_the_committed_list_parses_and_the_builder_is_repeatable() -> None:
    with gzip.open(tp.REPO_ROOT / "assets" / "geonames" / "localities.tsv.gz", "rt", encoding="utf-8") as rows:
        parsed = [row.rstrip("\n").split("\t") for row in rows]
    assert len(parsed) > 50_000
    assert all(name and abs(float(lat)) <= 90 and abs(float(lon)) <= 180 for name, lat, lon in parsed)

    def _row(name: str, country: str) -> str:
        return "\t".join(["1", name, name, "", "10", "20", "P", "PPL", country, ""])

    export = "\n".join([_row("Exampleton", "ES"), _row("Elsewhere", "US")])
    assert gzip.decompress(build(export)) == b"Exampleton\t10.0000\t20.0000"
    assert build(export) == build(export)


# ------------------------------------------------------------ drives
def _s(minute: int, km: float, **kw) -> TeslaSample:
    base = dict(ts=T0 + minute * 60, battery_pct=80.0, range_km=380.0, charging_state="Disconnected",
                charger_power_kw=0.0, charge_energy_added_kwh=0.0, odometer_km=km,
                shift_state=None, speed_kmh=None, at_home=False)
    base.update(kw)
    return TeslaSample(**base)


def _ends(samples, places) -> tuple:
    [d] = th.build_sessions(samples, 60.0, places)[0]
    return d.start_place, d.start_about, d.end_place, d.end_about


def test_a_closely_read_drive_names_both_ends() -> None:
    samples = [_s(0, 100, at_home=True), _s(4, 102, shift_state="D"), _s(20, 118, shift_state="D"), _s(24, 120)]
    assert _ends(samples, {samples[3].ts: "Exampleton"}) == ("Home", False, "Exampleton", False)


def test_a_coarse_read_makes_the_end_about_but_not_a_settled_start() -> None:
    samples = [_s(0, 100), _s(30, 102, shift_state="D"), _s(34, 120)]
    names = {samples[0].ts: "Exampleton", samples[2].ts: "Sampleford"}
    # The car had not moved since it was read parked at the start, so it left from there.
    assert _ends(samples, names) == ("Exampleton", False, "Sampleford", False)
    # No read while driving at all: the end is far from the drive.
    assert _ends([samples[0], samples[2]], names) == ("Exampleton", False, "Sampleford", True)


def test_a_start_with_no_place_takes_the_last_placed_read_while_the_odometer_stayed() -> None:
    placed, unplaced = _s(0, 100), _s(30, 100, at_home=None)
    samples = [placed, unplaced, _s(40, 102, shift_state="D"), _s(44, 120)]
    names = {placed.ts: "Exampleton", samples[3].ts: "Sampleford"}
    assert _ends(samples, names) == ("Exampleton", False, "Sampleford", False)
    # From a read before the scan, as the store passes it in.
    [drive] = th.build_sessions(samples[1:], 60.0, names, placed=(100.0, "Exampleton"))[0]
    assert (drive.start_place, drive.start_about, drive.anchor_ts) == ("Exampleton", False, unplaced.ts)
    # Once the odometer moved, that place says nothing about the start.
    [drive] = th.build_sessions(samples[1:], 60.0, names, placed=(90.0, "Exampleton"))[0]
    assert (drive.start_place, drive.start_about) == (None, False)


def test_an_end_with_no_position_is_unknown_and_never_about() -> None:
    samples = [_s(0, 100, at_home=None), _s(60, 120, at_home=None)]
    assert _ends(samples, {}) == (None, False, None, False)


def test_places_are_stored_for_parked_reads_only(tmp_path) -> None:
    db = tmp_path / "tesla.sqlite3"
    th.init_db(db)
    parked, driving, arrived = _s(0, 100), _s(4, 110, shift_state="D"), _s(8, 120)
    th.record_sample(parked, db, place="Exampleton")
    th.record_sample(driving, db, place="Passed through")
    th.record_sample(arrived, db, place="Sampleford")
    th.refresh_sessions(th.TeslaHistoryConfig(), db)

    [drive] = th.recent_sessions(path=db)["drives"]
    assert (drive["start_place"], drive["end_place"]) == ("Exampleton", "Sampleford")
    assert drive["start_about"] is False and drive["end_about"] is False
    with sqlite3.connect(db) as conn:
        assert [r[0] for r in conn.execute("SELECT place FROM samples ORDER BY ts")] == [
            "Exampleton", None, "Sampleford"]


def test_an_older_store_gains_the_place_columns_and_keeps_its_drives(tmp_path) -> None:
    db = tmp_path / "tesla.sqlite3"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE drives (start_ts INTEGER PRIMARY KEY, end_ts INTEGER NOT NULL,"
                     " km REAL NOT NULL, start_pct REAL, end_pct REAL, energy_kwh REAL)")
        conn.execute("INSERT INTO drives VALUES (?, ?, 5.0, 80, 79, 0.6)", (T0, T0 + 600))
    conn.close()
    th.init_db(db)
    th.init_db(db)
    [drive] = th.recent_sessions(path=db)["drives"]
    assert drive["km"] == 5.0 and drive["start_place"] is None and drive["start_about"] is False


# --------------------------------------------------------------- one day
def _at(*when: int) -> int:
    return int(datetime(*when, tzinfo=HOME_TZ).timestamp())


def test_day_range_is_the_local_day_and_sums_only_its_own_rows(tmp_path) -> None:
    db = tmp_path / "tesla.sqlite3"
    th.init_db(db)
    # The clocks go back on 25 October 2026, so that day has 25 hours.
    starts = [_at(2026, 10, 24, 23, 59), _at(2026, 10, 25, 0, 0), _at(2026, 10, 25, 23, 59),
              _at(2026, 10, 26, 0, 0)]
    with sqlite3.connect(db) as conn:
        for km, ts in enumerate(starts, 1):
            conn.execute("INSERT INTO drives (start_ts, end_ts, km, energy_kwh) VALUES (?, ?, ?, 1.0)",
                         (ts, ts + 60, km * 10))
        # A charge through midnight belongs to the day it began.
        conn.execute("INSERT INTO charging_sessions (start_ts, end_ts, kwh_added, peak_kw, start_pct,"
                     " end_pct, location, source) VALUES (?, ?, 9.0, 7.4, 50, 65, 'home', 'car')",
                     (_at(2026, 10, 25, 23, 0), _at(2026, 10, 26, 2, 0)))
    conn.close()

    day = th.day_history(date(2026, 10, 25), db)
    assert [d["start_ts"] for d in day["drives"]] == starts[1:3]
    [bucket] = day["buckets"]
    assert (bucket["km"], bucket["drives"], bucket["charged_kwh"], bucket["charged_home_kwh"]) == (50.0, 2, 9.0, 9.0)
    assert bucket["kwh_per_100km"] == 4.0
    assert th.day_history(date(2026, 10, 26), db)["charging"] == []
    assert th.day_history(date(2026, 10, 1), db) == {"buckets": [], "drives": [], "charging": []}


def test_sample_fields_carry_no_place() -> None:
    """The latest sample is served by the API, so a place must stay out of it."""
    assert "place" not in replace(_s(0, 1)).to_dict()

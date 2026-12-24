"""The trail store and its device config, with synthetic devices and points."""

from __future__ import annotations

import json
from pathlib import Path

from src.devices.car import tesla_history as th
from src.devices.car import trail


def test_devices_come_from_the_config_and_bad_ids_are_skipped(tmp_path: Path) -> None:
    config = tmp_path / "car_trail.json"
    config.write_text(json.dumps({"devices": {
        "phone-a": {"label": "Person A"}, "phone-b": {}, "Bad Id": {"label": "x"}, "car": {"label": "y"},
    }}), encoding="utf-8")
    devices = trail.load_devices(config)
    assert {d.device_id: d.label for d in devices.values()} == {"phone-a": "Person A", "phone-b": "phone-b"}
    assert trail.load_devices(tmp_path / "missing.json") == {}
    config.write_text("{not json", encoding="utf-8")
    assert trail.load_devices(config) == {}


def test_the_secret_key_is_the_device_id_in_capitals() -> None:
    assert trail.secret_env_key("phone-a") == "CAR_TRAIL_SECRET_PHONE_A"


def test_the_committed_sample_declares_only_placeholder_devices() -> None:
    sample = Path(__file__).resolve().parents[2] / "config" / "car_trail.sample.json"
    assert set(trail.load_devices(sample)) == {"phone-a", "phone-b"}


def test_points_are_kept_once_per_device_and_second_and_read_by_window(tmp_path: Path) -> None:
    db = tmp_path / "tesla.sqlite3"
    th.init_db(db)
    points = [trail.TrailPoint("phone-a", 100, 10.0, 20.0), trail.TrailPoint("phone-a", 100, 10.5, 20.5),
              trail.TrailPoint("car", 100, 10.0, 20.0, speed_kmh=40.0, gear="D"),
              trail.TrailPoint("phone-a", 300, 10.1, 20.0)]
    assert th.record_trail_points(points, db) == 3
    with th.connect_store(db) as conn:
        window = trail.points_between(conn, 100, 200)
    assert [(p.device, p.ts, p.lat) for p in window] == [("car", 100, 10.0), ("phone-a", 100, 10.0)]
    assert window[0].gear == "D"


def test_a_point_never_shows_its_coordinates_in_a_log() -> None:
    assert "10.25" not in repr(trail.TrailPoint("phone-a", 1, 10.25, 20.25))

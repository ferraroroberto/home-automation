"""AC presets: the store, the all-or-nothing load, and which units switch now."""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List

import pytest

from src import telemetry
from src._schedule_store import StoreUnreadableError, last_fire
from src.devices.hvac import hvac_automation as hvac
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.hvac_automation import (
    BoostCoordinatorConfig,
    ScheduleEntry,
    TempRule,
)
from src.devices.hvac.melcloud_client import DeviceInfo
from src.local_time import HOME_TZ

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri"]
TUESDAY_NOON = datetime(2026, 1, 6, 12, 0, tzinfo=HOME_TZ)


@pytest.fixture(autouse=True)
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module, name, file in (
        (presets, "PRESETS_PATH", "hvac_presets.json"),
        (hvac, "RULES_PATH", "hvac_rules.json"),
        (hvac, "SCHEDULES_PATH", "hvac_schedules.json"),
        (hvac, "BOOST_CONFIG_PATH", "hvac_boost.json"),
    ):
        monkeypatch.setattr(module, name, tmp_path / file)
    return tmp_path


def _entry(entry_id: str, time: str, power: bool = True, **kw: Any) -> ScheduleEntry:
    return ScheduleEntry(id=entry_id, time=time, power=power, operation_mode="Heat", **kw)


def _use(heat: float, on: str = "14:00", off: str = "22:00") -> presets.AcSettings:
    """Put a small plan for two units in use and hand it back."""
    hvac.save_rules({u: TempRule(enabled=True, heat_target=heat) for u in ("u1", "u2")})
    hvac.save_schedules({
        "u1": [
            _entry("on", on), _entry("off", off, power=False),
            _entry("summer", "10:00", enabled=False),
        ],
        "u2": [_entry("on", on, days=WEEKDAYS)],
    })
    hvac.save_boost_config(BoostCoordinatorConfig(admission_margin_w=heat * 10))
    return presets.current_settings()


def _unit(uid: str = "u1", **kw: Any) -> DeviceInfo:
    base: Dict[str, Any] = dict(
        unit_id=uid, name=uid, building="Home", power=False, operation_mode="Heat",
        room_temperature=19.0, set_temperature=20.0, fan_speed="Auto",
    )
    return DeviceInfo(**{**base, **kw})


def _events(event_type: str) -> List[Dict[str, Any]]:
    return telemetry.read_events(domain="hvac", event_type=event_type)


# ---------------------------------------------------------------- save and load
def test_loading_restores_every_setting_switched_off_entries_included() -> None:
    winter = _use(18.0)
    saved = presets.create_preset("Winter")
    _use(23.0, on="06:00")

    loaded = presets.load_preset(saved.id)

    assert presets.current_settings() == winter
    assert [e.enabled for e in winter.schedules["u1"]] == [True, True, False]
    assert loaded.hash == presets.settings_hash(winter) != loaded.previous_hash


def test_a_load_keeps_the_outgoing_settings_and_loading_that_copy_undoes_it() -> None:
    _use(18.0)
    winter = presets.create_preset("Winter")
    edited = _use(19.5)

    presets.load_preset(winter.id)
    backup = presets.load_store().get(presets.BACKUP_ID)
    assert backup.automatic and backup.settings == edited

    presets.load_preset(presets.BACKUP_ID)
    store = presets.load_store()
    assert presets.current_settings() == edited
    assert store.loaded_id == winter.id  # it was the one loaded, and edited, before
    assert store.get(presets.BACKUP_ID).settings == winter.settings  # so it can be redone


@pytest.mark.parametrize("writer", ["save_rules", "save_schedules", "save_boost_config"])
def test_a_load_that_fails_part_way_leaves_every_file_as_it_was(
    writer: str, stores: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(18.0)
    winter = presets.create_preset("Winter")
    _use(23.0)
    before = {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")}
    assert len(before) == 4

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(hvac, writer, refuse)
    with pytest.raises(OSError):
        presets.load_preset(winter.id)
    assert {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")} == before


@pytest.mark.parametrize("refused", ["hvac_schedules", "hvac_presets", "hvac_boost"])
def test_a_refused_rename_puts_back_the_files_already_in_place(
    refused: str, stores: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(18.0)
    winter = presets.create_preset("Winter")
    _use(23.0)
    before = {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")}
    real = os.replace

    def replace(src: Any, dst: Any) -> None:
        if Path(src).name == f"{refused}.new.json":
            raise PermissionError("in use by another process")
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PermissionError):
        presets.load_preset(winter.id)
    assert {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")} == before


def test_a_disk_that_fills_up_half_way_touches_no_live_file(
    stores: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src._atomic_json as atomic_json

    _use(18.0)
    winter = presets.create_preset("Winter")
    _use(23.0)
    before = {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")}
    real, left = atomic_json.write_bytes, [2]

    def write(path: Any, data: bytes) -> None:
        left[0] -= 1
        if left[0] < 0:
            raise OSError("no space left on device")
        real(path, data)

    monkeypatch.setattr(atomic_json, "write_bytes", write)
    with pytest.raises(OSError):
        presets.load_preset(winter.id)
    assert {p.name: p.read_bytes() for p in stores.glob("hvac_*.json")} == before


def test_a_failed_load_removes_a_file_that_was_not_there(
    stores: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = presets.AcSettings(rules={"u1": TempRule(enabled=True, heat_target=20.0)})
    preset = presets.create_preset("First", settings)

    def refuse(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(hvac, "save_schedules", refuse)
    with pytest.raises(OSError):
        presets.load_preset(preset.id)
    assert not (stores / "hvac_rules.json").exists()


def test_a_one_off_that_has_passed_is_switched_off_by_the_load() -> None:
    _use(18.0)
    late = _entry("once", "09:00", date="2020-01-01")
    preset = presets.create_preset("Old", presets.AcSettings(schedules={"u1": [late]}))
    presets.load_preset(preset.id)
    assert [e.enabled for e in hvac.load_schedules()["u1"]] == [False]


# ------------------------------------------------------------- loaded and edited
def test_the_hash_ignores_one_offs_and_number_types_but_not_a_changed_target() -> None:
    base = _use(18.0)
    same = presets.AcSettings(
        {uid: TempRule(enabled=True, heat_target=18) for uid in base.rules},
        {**base.schedules, "u1": [*base.schedules["u1"], _entry("once", "18:00", date="2026-01-06")]},
        base.coordinator,
    )
    assert presets.settings_hash(same) == presets.settings_hash(base)
    assert presets.settings_hash(_use(18.5)) != presets.settings_hash(base)


def test_names_are_needed_unique_and_bounded() -> None:
    _use(18.0)
    presets.create_preset("  Winter   pack ")
    assert presets.load_store().presets[0].name == "Winter pack"
    for bad in ("", "   ", "winter PACK", "x" * 41):
        with pytest.raises(ValueError):
            presets.create_preset(bad)
    assert len(presets.load_store().presets) == 1


def test_a_preset_is_renamed_overwritten_and_deleted() -> None:
    _use(18.0)
    preset = presets.create_preset("Winter")
    presets.update_preset(preset.id, name="Cold spell")
    now_in_use = _use(20.0)
    updated = presets.update_preset(preset.id, from_current=True)
    assert (updated.name, updated.settings) == ("Cold spell", now_in_use)

    presets.delete_preset(preset.id)
    store = presets.load_store()
    assert store.presets == () and store.loaded_id is None
    assert presets.current_settings() == now_in_use
    with pytest.raises(presets.PresetNotFoundError):
        presets.load_preset(preset.id)


def test_an_unreadable_preset_is_never_dropped_silently(stores: Path) -> None:
    _use(18.0)
    presets.create_preset("Winter")
    path = stores / "hvac_presets.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["presets"][0]["rules"] = "broken"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(StoreUnreadableError):
        presets.create_preset("Another")
    assert json.loads(path.read_text(encoding="utf-8")) == raw


def test_a_value_only_the_import_refuses_does_not_lock_the_presets_away() -> None:
    _use(18.0)
    odd = ScheduleEntry(id="on", time="08:00", operation_mode="heat")  # the unit API takes it
    hvac.save_schedules({"u1": [odd]})
    preset = presets.create_preset("Odd")
    presets.load_preset(preset.id)
    assert presets.load_store().get(preset.id).settings.schedules == {"u1": [odd]}


# ---------------------------------------------------------------------- import
def test_an_export_reads_back_as_the_same_settings() -> None:
    settings = _use(18.0)
    exported = json.loads(json.dumps(settings.to_json()))
    exported["boost_coordinator"]["min_settle_interval_s"] = 300  # the API's extra key
    assert presets.parse_settings({**exported, "label": "base"}) == settings


@pytest.mark.parametrize(("path", "value", "named"), [
    (("rules",), None, "rules"),
    (("rules", "u1", "heat_target"), "warm", "rules.u1.heat_target"),
    (("rules", "u1", "setpoint"), 20, "rules.u1.setpoint"),
    (("rules", "u1", "boost_offset_c"), None, "rules.u1.boost_offset_c"),
    (("schedules", "u1"), {}, "schedules.u1"),
    (("schedules", "u1", 0, "time"), "25:00", "schedules.u1[0].time"),
    (("schedules", "u1", 0, "days"), ["someday"], "schedules.u1[0].days"),
    (("schedules", "u1", 0, "date"), "tomorrow", "schedules.u1[0].date"),
    (("schedules", "u1", 0, "operation_mode"), "Toast", "schedules.u1[0].operation_mode"),
    (("schedules", "u1", 1, "id"), "on", "schedules.u1"),
    (("schedules", "u1", 0, "operation_mode"), ["Heat"], "schedules.u1[0].operation_mode"),
    (("schedules", "u1", 0, "days"), 5, "schedules.u1[0].days"),
    (("schedules", "u1", 0, "pwr"), False, "schedules.u1[0].pwr"),
    (("boost_coordinator",), None, "boost_coordinator"),
    (("boost_coordinator", "settle_interval_s"), 60, "settle_interval_s"),
    (("boost_coordinator", "settle_interval_s"), "600", "boost_coordinator.settle_interval_s"),
    (("boost_coordinator", "settle_interval_s"), 600.5, "boost_coordinator.settle_interval_s"),
])
def test_a_malformed_import_names_the_field(path: tuple, value: Any, named: str) -> None:
    raw: Any = json.loads(json.dumps(_use(18.0).to_json()))
    target = raw
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError, match=named.replace("[", r"\[").replace("]", r"\]")):
        presets.parse_settings(raw)


# ------------------------------------------------------- what a load switches now
def _actions(entries: List[ScheduleEntry], now: datetime, **unit: Any) -> List[str]:
    settings = presets.AcSettings(schedules={"u1": entries})
    return [s.action for s in presets.plan_switches(settings, [_unit(**unit)], now)]


def test_a_stop_that_has_passed_today_turns_a_running_unit_off() -> None:
    plan = [_entry("on", "05:00"), _entry("off", "11:00", power=False)]
    assert _actions(plan, TUESDAY_NOON, power=True) == ["off"]
    assert _actions(plan, TUESDAY_NOON, power=False) == []


def test_a_start_that_has_passed_and_not_its_stop_turns_the_unit_on() -> None:
    plan = [_entry("on", "05:00"), _entry("off", "13:00", power=False)]
    assert _actions(plan, TUESDAY_NOON, power=False) == ["on"]
    assert _actions(plan, TUESDAY_NOON, power=True) == []
    assert _actions(plan, TUESDAY_NOON, power=True, operation_mode="Cool") == ["mode"]


def test_yesterdays_last_entry_still_decides_this_morning() -> None:
    plan = [_entry("on", "14:00"), _entry("off", "22:00", power=False)]
    assert _actions(plan, TUESDAY_NOON, power=True) == ["off"]


def test_a_unit_with_no_entry_that_ran_is_left_alone() -> None:
    assert _actions([], TUESDAY_NOON, power=True) == []
    assert _actions([_entry("on", "05:00", enabled=False)], TUESDAY_NOON, power=False) == []
    assert _actions([_entry("on", "05:00", date="2026-01-07")], TUESDAY_NOON, power=False) == []


def test_a_one_off_decides_for_a_day_and_not_months_later() -> None:
    assert _actions([_entry("on", "18:00", date="2026-01-05")], TUESDAY_NOON, power=False) == ["on"]
    assert _actions([_entry("on", "18:00", date="2025-07-01")], TUESDAY_NOON, power=False) == []


def test_last_fire_looks_back_to_the_day_the_entry_last_ran() -> None:
    weekday = _entry("on", "14:00", days=WEEKDAYS)
    monday = last_fire(weekday, datetime(2026, 1, 5, 9, 0, tzinfo=HOME_TZ))
    assert monday == datetime(2026, 1, 2, 14, 0, tzinfo=HOME_TZ)  # the Friday before


# ------------------------------------------------------------- weekend targets
def test_a_weekend_target_steers_on_saturday_and_sunday_only() -> None:
    rule = TempRule(enabled=True, heat_target=18.0, weekend_heat_target=19.0, cool_target=26.0)
    days = {day: hvac.target_for_mode(rule, "Heat", date(2026, 1, day)) for day in range(5, 13)}
    assert days == {5: 18, 6: 18, 7: 18, 8: 18, 9: 18, 10: 19, 11: 19, 12: 18}
    # A rule without one behaves the same every day.
    assert {hvac.target_for_mode(rule, "Cool", date(2026, 1, d)) for d in (9, 10)} == {26.0}


# -------------------------------------------------------------- change record
def test_a_load_is_recorded_with_both_hashes_and_the_settings() -> None:
    _use(18.0)
    winter = presets.create_preset("Winter")
    _use(23.0)
    loaded = presets.load_preset(winter.id)
    presets.record_load(loaded, [], ["u2"])
    (event,) = _events("preset_load")
    payload = event["payload"]
    assert (payload["preset"], payload["previous_preset"]) == ("Winter", "Winter")
    assert (payload["hash"], payload["previous_hash"]) == (loaded.hash, loaded.previous_hash)
    assert presets.parse_settings(payload["settings"]) == winter.settings
    assert (event["outcome"], event["severity"], payload["failed"]) == ("error", "warning", ["u2"])


def test_an_edit_is_recorded_once_and_a_save_without_change_is_not() -> None:
    _use(18.0)
    for heat in (19.0, 19.0):
        with presets.recorded_edit("rule", "u1"):
            hvac.set_rule("u1", TempRule(enabled=True, heat_target=heat))
    (event,) = _events("settings_edit")
    assert event["entity_id"] == "u1" and event["payload"]["what"] == "rule"
    assert event["payload"]["settings"]["heat_target"] == 19.0
    assert event["payload"]["hash"] != event["payload"]["previous_hash"]


# ----------------------------------------------------------------- description
def test_a_description_is_saved_edited_cleaned_and_bounded() -> None:
    _use(18.0)
    preset = presets.create_preset("Winter", description="  Made-up purpose.  \n\n  Second   line. ")
    assert presets.load_store().get(preset.id).description == "Made-up purpose.\n\nSecond line."
    assert presets.create_preset("Plain").description == ""

    presets.update_preset(preset.id, description="Another made-up text")
    assert presets.load_store().get(preset.id).description == "Another made-up text"
    presets.update_preset(preset.id, description="")
    assert presets.load_store().get(preset.id).description == ""
    with pytest.raises(ValueError):
        presets.update_preset(preset.id, description="x" * (presets.MAX_DESCRIPTION + 1))
    with pytest.raises(ValueError):
        presets.create_preset("Long", description="x" * (presets.MAX_DESCRIPTION + 1))


def test_a_file_written_before_descriptions_still_loads(stores: Path) -> None:
    _use(18.0)
    preset = presets.create_preset("Winter")
    path = stores / "hvac_presets.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    for item in raw["presets"]:
        del item["description"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert presets.load_store().get(preset.id).description == ""


def test_overwriting_with_the_settings_in_use_keeps_the_description() -> None:
    _use(18.0)
    preset = presets.create_preset("Winter", description="Made-up purpose")
    _use(20.0)
    updated = presets.update_preset(preset.id, from_current=True)
    assert updated.description == "Made-up purpose"
    assert presets.load_store().get(preset.id).description == "Made-up purpose"


def test_a_description_is_no_part_of_the_hash_that_marks_a_preset_edited() -> None:
    settings = _use(18.0)
    preset = presets.create_preset("Winter", description="Made-up purpose")
    presets.update_preset(preset.id, description="Reworded")
    assert presets.settings_hash(presets.load_store().get(preset.id).settings) == (
        presets.settings_hash(settings))
    assert "description" not in json.dumps(settings.to_json())

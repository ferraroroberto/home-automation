"""The Tesla settings store, the request count, and the guard that keeps the month in budget."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.devices.car import tesla_budget as tb
from src.devices.car import tesla_client as tc
from src.devices.car.tesla_auth import TeslaAppConfig
from src.devices.car.tesla_settings import (
    TeslaSettings,
    load_tesla_settings,
    save_tesla_settings,
)
from src.local_time import HOME_TZ


def _usage_from(counts: dict, now: datetime) -> tb.Usage:
    """What ``load_usage`` would answer for in-memory day counts."""
    if not counts:
        return tb.Usage()
    today, first = now.date(), min(counts)
    window = today - timedelta(days=6)
    since = max(window, first)
    return tb.Usage(
        today=counts.get(today, 0),
        month=sum(n for day, n in counts.items() if day >= today.replace(day=1)),
        recent=sum(n for day, n in counts.items() if day >= window),
        recent_since=datetime(since.year, since.month, since.day, tzinfo=HOME_TZ).timestamp(),
        counted_since=first,
    )


@pytest.mark.parametrize(("active", "cost"), [
    pytest.param(True, 1, id="always-driving"),
    pytest.param(False, 2, id="always-awake-idle"),
])
def test_the_guard_slows_before_the_budget_and_never_crosses_it(active: bool, cost: int) -> None:
    """A whole month of the worst case, on a fake clock and a request counter."""
    settings = TeslaSettings(enabled=True, active_interval_s=60, idle_interval_s=60)
    now, end = datetime(2026, 6, 1, tzinfo=HOME_TZ), datetime(2026, 7, 1, tzinfo=HOME_TZ)
    counts: dict = {}
    used, used_when_slowed = 0, None
    last_read = None
    while now < end:
        status = tb.evaluate(settings, _usage_from(counts, now), now)
        interval = status.active_interval_s if active else status.idle_interval_s
        due = last_read is None or (now - last_read).total_seconds() >= interval
        if status.guard is tb.GuardState.SLOWED and used_when_slowed is None:
            used_when_slowed = used
        if due and status.guard is not tb.GuardState.PAUSED:
            last_read = now
            used += cost
            counts[now.date()] = counts.get(now.date(), 0) + cost
        now += timedelta(seconds=60)

    budget = tb.ALLOWANCE_REQUESTS * settings.budget_share
    assert used_when_slowed is not None and used_when_slowed < budget / 2
    assert used <= budget
    # Slowed, not used up early: the car is still read on the last day.
    assert last_read is not None and end - last_read < timedelta(days=1)


def test_the_default_cadence_is_left_alone() -> None:
    now = datetime(2026, 6, 16, tzinfo=HOME_TZ)
    usage = tb.Usage(today=0, month=1200, recent=560, recent_since=now.timestamp() - 7 * 86400)
    status = tb.evaluate(TeslaSettings(enabled=True), usage, now)
    assert (status.guard, status.projected_requests) == (tb.GuardState.CLEAR, 2400)
    assert (status.active_interval_s, status.idle_interval_s) == (240, 1800)


def test_a_smaller_share_makes_the_guard_step_in_sooner() -> None:
    now = datetime(2026, 6, 16, tzinfo=HOME_TZ)
    usage = tb.Usage(today=0, month=1200, recent=560, recent_since=now.timestamp() - 7 * 86400)
    guards = [tb.evaluate(TeslaSettings(enabled=True, budget_share=s), usage, now).guard for s in (0.5, 0.4, 0.2)]
    assert guards == [tb.GuardState.CLEAR, tb.GuardState.SLOWED, tb.GuardState.PAUSED]


def test_the_count_survives_a_restart_and_splits_by_day_and_month(tmp_path: Path) -> None:
    db = tmp_path / "requests.sqlite3"
    assert tb.load_usage(path=db) == tb.Usage() and not db.exists()
    for moment, times in (
        (datetime(2026, 5, 31, 23, 59, tzinfo=HOME_TZ), 3),
        (datetime(2026, 6, 1, 0, 1, tzinfo=HOME_TZ), 2),
        (datetime(2026, 6, 2, 12, 0, tzinfo=HOME_TZ), 1),
    ):
        for _ in range(times):
            tb.record_request(moment, db)
    usage = tb.load_usage(datetime(2026, 6, 2, 13, 0, tzinfo=HOME_TZ), db)
    assert (usage.today, usage.month, usage.recent) == (1, 3, 6)
    assert usage.counted_since is not None and usage.counted_since.isoformat() == "2026-05-31"


def test_a_request_is_counted_before_it_is_sent_and_not_sent_uncounted(tmp_path: Path, monkeypatch) -> None:
    sent: list = []

    class _Session:
        async def get(self, url, headers):
            sent.append(tb.load_usage().month)

    async def _token(_config) -> str:
        return "token"

    monkeypatch.setattr(tc, "access_token", _token)
    config = TeslaAppConfig("id", "secret", "", "https://fleet.invalid", tmp_path / "tokens.json")
    asyncio.run(tc._get(_Session(), config, "/api/1/vehicles"))
    assert sent == [1]

    def _full() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tc, "record_request", _full)
    with pytest.raises(OSError):
        asyncio.run(tc._get(_Session(), config, "/api/1/vehicles"))
    assert sent == [1]


def test_a_saved_setting_wins_over_env_and_the_rest_still_follow_it(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "tesla_settings.json"
    monkeypatch.setenv("TESLA_SAMPLER_ENABLED", "1")
    monkeypatch.setenv("TESLA_IDLE_INTERVAL_S", "900")
    monkeypatch.setenv("TESLA_USABLE_KWH", "75")
    assert load_tesla_settings(path).idle_interval_s == 900

    saved = save_tesla_settings({"idle_interval_s": 3600}, path)
    assert (saved.enabled, saved.idle_interval_s, saved.usable_kwh) == (True, 3600, 75)
    assert json.loads(path.read_text(encoding="utf-8")) == {"idle_interval_s": 3600}


@pytest.mark.parametrize("changes", [
    {"active_interval_s": 5}, {"idle_interval_s": 10**9}, {"usable_kwh": float("nan")},
    {"budget_share": 1.5}, {"home_radius_m": True}, {"home_charger": "other"},
])
def test_a_refused_value_saves_nothing(tmp_path: Path, changes: dict) -> None:
    path = tmp_path / "tesla_settings.json"
    with pytest.raises(ValueError):
        save_tesla_settings({"enabled": True, **changes}, path)
    assert not path.exists()


def test_a_saved_value_out_of_range_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "tesla_settings.json"
    path.write_text('{"active_interval_s": 1, "usable_kwh": 80, "enabled": "yes"}', encoding="utf-8")
    settings = load_tesla_settings(path)
    assert (settings.enabled, settings.active_interval_s, settings.usable_kwh) == (False, 240, 80)


def test_the_committed_sample_shows_the_defaults() -> None:
    sample = Path(__file__).resolve().parents[2] / "config" / "tesla_settings.sample.json"
    assert load_tesla_settings(sample) == TeslaSettings()

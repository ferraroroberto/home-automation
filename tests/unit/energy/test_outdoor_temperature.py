"""Open-Meteo's hourly answer grouped by local day, and the day's mean."""

from __future__ import annotations

from datetime import date

from src.energy.solar.outdoor_temperature import parse_hourly


def test_hours_group_by_local_date_and_a_thin_day_has_no_mean() -> None:
    times = [f"2026-01-06T{h:02d}:00" for h in range(24)] + ["2026-01-07T00:00", "bad"]
    temps = [float(h) for h in range(24)] + [None, 3.0]

    result = parse_hourly({"hourly": {"time": times, "temperature_2m": temps}}, date(2026, 1, 7))

    assert result.hourly[date(2026, 1, 6)][23] == 23.0
    assert result.mean(date(2026, 1, 6)) == 11.5
    assert result.hourly[date(2026, 1, 7)][0] is None
    assert result.mean(date(2026, 1, 7)) is None
    assert result.forecast_from == date(2026, 1, 7)

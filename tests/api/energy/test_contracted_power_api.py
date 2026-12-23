"""API smoke for ``GET/PUT /api/energy/contracted-power``.

Both stores (the tariff and the alert prefs) are redirected to ``tmp_path``
and the Telegram probe is faked, so no real config is read or written.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient


def _redirect(monkeypatch, tmp_path, *, tariff: bool = True) -> None:
    import app.webapp.routers.energy.contracted_power as route_mod
    import src.energy.billing.tariff as tariff_mod
    import src.energy.meters.contracted_power as cp_mod

    tariff_path = tmp_path / "tariff.json"
    if tariff:
        tariff_path.write_text(
            json.dumps({"periods": {"P1": {"price_eur_kwh": 0.2}}, "fixed": {"contracted_power_kw": 4.6}}),
            encoding="utf-8",
        )
    monkeypatch.setattr(tariff_mod, "DEFAULT_PATH", tariff_path)
    monkeypatch.setattr(cp_mod, "DEFAULT_PATH", tmp_path / "alert.json")
    monkeypatch.setattr(route_mod, "is_notify_configured", lambda: True)


def test_round_trip_kw_and_alert_settings(client: TestClient, monkeypatch, tmp_path) -> None:
    _redirect(monkeypatch, tmp_path)

    body = client.get("/api/energy/contracted-power").json()
    assert body["contracted_power_kw"] == 4.6
    assert body["prefs"] == {"enabled": True, "warn_fraction": 0.5, "telegram": True, "voice": True}
    assert body["curve"][-1]["up_to"] is None
    assert body["telegram_configured"] is True

    resp = client.put("/api/energy/contracted-power", json={"contracted_power_kw": 5.75})
    assert resp.status_code == 200
    assert resp.json()["contracted_power_kw"] == 5.75

    resp = client.put("/api/energy/contracted-power", json={"warn_fraction": 0.3, "voice": False})
    assert resp.json()["prefs"] == {"enabled": True, "warn_fraction": 0.3, "telegram": True, "voice": False}

    reread = client.get("/api/energy/contracted-power").json()
    assert reread["contracted_power_kw"] == 5.75
    assert reread["prefs"]["voice"] is False


def test_rejects_a_bad_kw_and_reports_no_tariff(client: TestClient, monkeypatch, tmp_path) -> None:
    _redirect(monkeypatch, tmp_path)
    assert client.put("/api/energy/contracted-power", json={"contracted_power_kw": 0}).status_code == 400

    empty = tmp_path / "empty"
    empty.mkdir()
    _redirect(monkeypatch, empty, tariff=False)
    body = client.get("/api/energy/contracted-power").json()
    assert body["contracted_power_kw"] is None
    assert body["tariff_configured"] is False
    assert client.put("/api/energy/contracted-power", json={"contracted_power_kw": 4.6}).status_code == 400

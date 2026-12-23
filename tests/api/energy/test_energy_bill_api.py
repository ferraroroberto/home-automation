"""API coverage for the invoice ledger and the billing-period estimate."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from tests.unit.energy.test_bill import SYNTHETIC_INVOICE, _synthetic_hours


@pytest.fixture(autouse=True)
def _isolate_stores(monkeypatch, tmp_path):
    import app.webapp.routers.energy.energy as energy_router
    import src.energy.billing.tariff as tariff
    import src.energy.invoice_ledger as ledger

    tariff_path = tmp_path / "tariff.json"
    tariff_path.write_text(json.dumps({
        "currency": "EUR", "tariff_name": "Synthetic", "calendar": "2.0TD",
        "periods": {"P1": {"price_eur_kwh": 0.5}, "P2": {"price_eur_kwh": 0.5},
                    "P3": {"price_eur_kwh": 0.5}},
        "fixed": {"contracted_power_kw": 4.6},
    }), encoding="utf-8")
    monkeypatch.setattr(tariff, "DEFAULT_PATH", tariff_path)
    monkeypatch.setattr(ledger, "DEFAULT_PATH", tmp_path / "invoices.json")
    monkeypatch.setattr(energy_router, "hourly_between", lambda start, end: _synthetic_hours())


def test_bill_without_invoices_names_no_source(client: TestClient) -> None:
    response = client.get("/api/energy/bill")

    assert response.status_code == 200
    assert response.json()["prices_from"] is None
    assert response.json()["billed"] == []


def test_posted_invoice_feeds_the_billing_estimate(client: TestClient) -> None:
    posted = client.post("/api/energy/invoices", json=SYNTHETIC_INVOICE)
    assert posted.status_code == 200
    assert posted.json()["id"] == "2026-03-01_2026-03-03"

    body = client.get("/api/energy/bill").json()

    assert body["prices_from"]["id"] == "2026-03-01_2026-03-03"
    assert body["prices_from"]["stale"] is True  # the synthetic invoice is months old
    assert body["billed"][0]["estimate"] == SYNTHETIC_INVOICE["total_eur"]
    assert body["current"]["estimate"] is True


def test_malformed_invoice_is_a_400(client: TestClient) -> None:
    response = client.post("/api/energy/invoices", json={"period_start": "2026-03-02"})

    assert response.status_code == 400

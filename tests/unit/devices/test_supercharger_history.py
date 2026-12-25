"""The Supercharger bill import: whole history, idempotent, and a refusal is never zero.

Every id, date and price is synthetic.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlsplit

import pytest

from src.devices.car import supercharger_history as sh
from src.devices.car import tesla_auth, tesla_history
from src.devices.car import tesla_client as tc


def _fee(total: Any, *, kind: str = "CHARGING", uom: str = "kwh", usage: Any = 20, currency: str = "EUR") -> Dict:
    return {"feeType": kind, "uom": uom, "usageBase": usage, "totalDue": total, "currencyCode": currency}


def _record(number: int, *fees: Dict) -> Dict[str, Any]:
    return {"sessionId": number, "chargeStartDateTime": f"2020-02-{number:02d}T10:00:00+01:00",
            "chargeStopDateTime": f"2020-02-{number:02d}T10:30:00+01:00", "fees": list(fees or (_fee(8.0),))}


class _Response:
    def __init__(self, status: int, body: Any) -> None:
        self.status, self._body = status, body

    async def json(self, content_type: Any = None) -> Any:
        return self._body

    async def text(self) -> str:
        return json.dumps(self._body)

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _Account:
    """A canned account that pages from 1, serves two records a page and rejects page 0 as Tesla does."""

    def __init__(self, records: List[Dict]) -> None:
        self.records, self.pages = records, []
        self.refusal: _Response | None = None

    async def get(self, session: Any, config: Any, path: str) -> _Response:
        assert urlsplit(path).path == "/api/1/dx/charging/history"
        page = int(parse_qs(urlsplit(path).query)["pageNo"][0])
        self.pages.append(page)
        if self.refusal is not None:
            return self.refusal
        if page < 1:
            return _Response(400, {"code": 400, "message": "Invalid page no"})
        first = (page - 1) * 2
        return _Response(200, {"data": self.records[first:first + 2], "totalResults": len(self.records)})


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "tesla.sqlite3"
    monkeypatch.setattr(tesla_history, "DEFAULT_DB_PATH", path)
    monkeypatch.setattr(tc, "is_configured", lambda config: True)
    monkeypatch.delenv("TESLA_VIN", raising=False)
    tesla_history.init_db()
    return path


def _account(monkeypatch, *args: Any, **kwargs: Any) -> _Account:
    account = _Account(*args, **kwargs)
    monkeypatch.setattr(tc, "_get", account.get)
    return account


def test_the_whole_history_is_imported_once_however_often_it_runs(store, monkeypatch) -> None:
    account = _account(monkeypatch, [_record(n) for n in range(1, 6)])
    for _ in range(2):
        status = asyncio.run(sh.import_history())
        assert (status.state, status.charges) == ("ok", 5)
    assert [bill.session_id for bill in sh.load_bills()] == ["1", "2", "3", "4", "5"]
    assert min(account.pages) == 1


def test_a_refused_page_logs_teslas_message(store, monkeypatch) -> None:
    _account(monkeypatch, []).refusal = _Response(400, {"code": 400, "message": "Invalid page no"})
    monkeypatch.setattr(tc, "load_app_config", lambda: object())
    history = asyncio.run(tc.read_charging_history())
    assert "HTTP 400: Invalid page no" in (history.error or "")


def test_a_login_without_the_scope_is_its_own_state_and_keeps_the_bills(store, monkeypatch) -> None:
    account = _account(monkeypatch, [_record(1)])
    assert sh.load_status().state == "never"
    account.refusal = _Response(403, {"error": "Unauthorized missing scopes"})
    assert asyncio.run(sh.import_history()).state == "scope_missing"

    account.refusal = None
    asyncio.run(sh.import_history())
    account.refusal = _Response(403, {"error": "missing scope: vehicle_charging_cmds"})
    status = asyncio.run(sh.import_history())
    assert (status.state, status.charges) == ("scope_missing", 1)


@pytest.mark.parametrize("refusal", [
    _Response(403, {"error": "forbidden"}),
    _Response(500, {}),
    _Response(200, {"unexpected": []}),
    _Response(200, {"data": [], "totalResults": 3}),
])
def test_an_unreadable_history_is_an_error_never_no_charges(store, monkeypatch, refusal) -> None:
    _account(monkeypatch, []).refusal = refusal
    assert asyncio.run(sh.import_history()).state == "error"


def test_an_account_with_no_charges_reads_ok(store, monkeypatch) -> None:
    _account(monkeypatch, [])
    status = asyncio.run(sh.import_history())
    assert (status.state, status.charges) == ("ok", 0)


def test_a_bill_sums_every_fee_and_takes_energy_only_from_kwh_fees() -> None:
    billed = tc.parse_billed_session(_record(1, _fee(8.0, usage=20), _fee(1.5, kind="PARKING", uom="min", usage=9)))
    assert (billed.kwh, billed.cost, billed.currency) == (20.0, 9.5, "EUR")
    by_minute = tc.parse_billed_session(_record(2, _fee(6.0, uom="min", usage=15)))
    assert (by_minute.kwh, by_minute.cost) == (None, 6.0)
    assert tc.parse_billed_session(_record(3, _fee(None))).cost is None
    mixed = tc.parse_billed_session(_record(4, _fee(1.0), _fee(1.0, currency="CHF")))
    assert (mixed.cost, mixed.currency) == (None, None)


def test_the_import_runs_again_after_a_while_or_a_new_login(store, monkeypatch) -> None:
    monkeypatch.setenv("TESLA_CLIENT_ID", "synthetic-client")
    tokens = tesla_auth.DEFAULT_TOKENS_PATH
    tokens.write_text("{}", encoding="utf-8")
    assert sh.import_due()
    account = _account(monkeypatch, [_record(1)])
    account.refusal = _Response(403, {"error": "missing scope"})
    checked = asyncio.run(sh.import_history()).checked_at
    assert checked is not None
    os.utime(tokens, (checked - 10, checked - 10))
    assert not sh.import_due(checked + 60)
    assert sh.import_due(checked + 6 * 3600)
    os.utime(tokens, (checked + 120, checked + 120))
    assert sh.import_due(checked + 180)

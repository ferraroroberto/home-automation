"""The served-model check run before a hub call names a model."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from src.voice import hub_models


def _mock_hub(monkeypatch, handler) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        hub_models.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


def _check(model: str) -> None:
    asyncio.run(hub_models.ensure_model_served(
        "http://hub.invalid/", model, client_id="home-automation/test", timeout_s=1.0
    ))


def _listing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"object": "list", "data": [{"id": "served"}]})


def test_served_model_passes_and_the_request_names_the_caller(monkeypatch) -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["client"] = request.headers.get("x-client-id")
        return _listing(request)

    _mock_hub(monkeypatch, handler)
    _check("served")
    assert seen == {"path": "/v1/models", "client": "home-automation/test"}


def test_unserved_model_raises_and_logs_one_line_naming_the_feature(monkeypatch, caplog) -> None:
    _mock_hub(monkeypatch, _listing)
    with caplog.at_level(logging.INFO, logger=hub_models.__name__):
        with pytest.raises(hub_models.ModelNotServedError):
            _check("absent")
    lines = [r.getMessage() for r in caplog.records if r.name == hub_models.__name__]
    assert len(lines) == 1
    assert "home-automation/test" in lines[0] and "absent" in lines[0]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(200, text="not json"), httpx.Response(200, json={})],
    ids=["http-500", "not-json", "no-data"],
)
def test_unreadable_list_is_not_confirmed_and_lets_the_call_run(
    monkeypatch, caplog, response
) -> None:
    _mock_hub(monkeypatch, lambda request: response)
    with caplog.at_level(logging.INFO, logger=hub_models.__name__):
        _check("absent")
    assert any("not confirmed" in r.getMessage() for r in caplog.records)

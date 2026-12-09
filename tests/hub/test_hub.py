"""The hub caller id and the served-model check run before a call names a model."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

import src.hub as hub


def _mock_hub(monkeypatch, handler) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(
        hub.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


def _check(model: str) -> None:
    asyncio.run(hub.ensure_model_served(
        "http://hub.invalid/", model, client_id="repo/test", timeout_s=1.0
    ))


def _listing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"object": "list", "data": [{"id": "served"}]})


def test_client_id_is_repo_slash_feature() -> None:
    repo, feature = hub.client_id("alarm-scene").split("/")
    assert repo and feature == "alarm-scene"


def test_served_model_passes_and_the_request_names_the_caller(monkeypatch) -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["client"] = request.headers.get("x-client-id")
        return _listing(request)

    _mock_hub(monkeypatch, handler)
    _check("served")
    assert seen == {"path": "/v1/models", "client": "repo/test"}


def test_unserved_model_raises_and_logs_one_line_naming_the_feature(monkeypatch, caplog) -> None:
    _mock_hub(monkeypatch, _listing)
    with caplog.at_level(logging.INFO, logger=hub.__name__):
        with pytest.raises(hub.ModelNotServedError):
            _check("absent")
    lines = [r.getMessage() for r in caplog.records if r.name == hub.__name__]
    assert len(lines) == 1
    assert "repo/test" in lines[0] and "absent" in lines[0]


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), httpx.Response(200, text="not json"), httpx.Response(200, json={})],
    ids=["http-500", "not-json", "no-data"],
)
def test_unreadable_list_is_not_confirmed_and_lets_the_call_run(
    monkeypatch, caplog, response
) -> None:
    _mock_hub(monkeypatch, lambda request: response)
    with caplog.at_level(logging.INFO, logger=hub.__name__):
        _check("absent")
    assert any("not confirmed" in r.getMessage() for r in caplog.records)

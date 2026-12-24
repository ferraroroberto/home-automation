"""Generalized action alias — ``POST /api/actions/{action_id}`` — and its
voice capability manifest, ``GET /api/capabilities``.

One stable surface over the existing per-device-family endpoints so an
external trigger (a Stream Deck button today, anything else later) needs to
know only an ``action_id``, not each domain's own path/id shape. Looks the id
up in ``app.webapp.actions_registry.ACTIONS``, runs the corresponding
existing call, and records one ``action``-domain telemetry event tagged with
the caller so these are distinguishable from webapp-UI-triggered calls to the
same underlying devices (e.g. a tap on the Security tab, which goes through
``POST /api/security/{action}`` directly and is never tagged here).
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

import aiohttp
from fastapi import APIRouter, HTTPException, Request

from app.webapp.actions_registry import (
    ACTIONS,
    ARG_SCHEMAS,
    DESCRIPTIONS,
    READ_ACTIONS,
    ActionArgumentError,
)
from src import telemetry
from src.devices.hvac.ac_targets import AcTargetError
from src.devices.tuya.blind_targets import BlindTargetError
from src.devices.tuya.tuya_client import (
    TuyaCommandError,
    TuyaConfigError,
    TuyaDeviceNotFoundError,
)
from src.quick_action_config import QuickActionConfigError
from src.safe_files.safe_body import limited_body
from src.security.risco_client import RiscoCommandError, RiscoConfigError
from src.voice.ha_client import HaClientError

#: An action names itself and a few settings.
MAX_BODY_BYTES = 64 * 1024

router = APIRouter()

# The voice connector's capability manifest (the fleet contract in project-scaffolding's architecture decisions):
# the contract version it speaks and the domain this app answers for.
CAPABILITY_CONTRACT = 1
CAPABILITY_DOMAIN = "home"

# Any external caller identifies itself via this header (same convention
# on the security router); unlike that router's fixed ha/voice-pe allowlist,
# this endpoint is meant for arbitrary future external triggers, so any
# short token is accepted verbatim rather than collapsed to a known set.
_AUTOMATION_SOURCE_HEADER = "x-automation-source"
_MAX_ACTOR_LEN = 32


def _actor_from_request(request: Request) -> str:
    raw = (request.headers.get(_AUTOMATION_SOURCE_HEADER) or "").strip().lower()
    return raw[:_MAX_ACTOR_LEN] if raw else "external"


# The bearer token a remote caller may send in the query string; not an action argument.
_TOKEN_PARAM = "token"

_NO_ARGS_SCHEMA: Dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}


async def _args_from_request(request: Request) -> Dict[str, Any]:
    """The request's JSON object body; ``{}`` when it sent none."""
    raw = await limited_body(request, MAX_BODY_BYTES)
    if not raw.strip():
        return {}
    try:
        args = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=422, detail="the request body is not valid JSON")
    if not isinstance(args, dict):
        raise HTTPException(status_code=422, detail="the request body must be a JSON object")
    return args


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, (AcTargetError, BlindTargetError, ActionArgumentError)):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, (RiscoConfigError, TuyaConfigError, QuickActionConfigError)):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, TuyaDeviceNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, HaClientError):
        return HTTPException(status_code=exc.status, detail=str(exc))
    if isinstance(exc, (RiscoCommandError, TuyaCommandError)):
        return HTTPException(status_code=502, detail=str(exc))
    return HTTPException(status_code=502, detail=str(exc))


@asynccontextmanager
async def _http_session(request: Request):
    """Reuse the lifespan-owned pool; create a temporary one outside a lifespan."""

    shared = getattr(request.app.state, "outbound_http", None)
    if shared is not None and not shared.closed:
        yield shared
        return
    async with aiohttp.ClientSession() as session:
        yield session


def _record_action_event(action_id: str, actor: str, outcome: str, error: Optional[str]) -> None:
    telemetry.record_event_quietly(
        "action",
        action_id,
        entity_id=action_id,
        source=actor,
        outcome=outcome,
        payload={"error": error} if error else None,
    )


async def _run_action(action_id: str, request: Request, args: Dict[str, Any]) -> Dict[str, Any]:
    handler = ACTIONS[action_id]
    actor = _actor_from_request(request)
    try:
        async with _http_session(request) as session:
            result = await handler(actor, session, args)
    except Exception as exc:  # noqa: BLE001 — mapped to a clean HTTP error below
        _record_action_event(action_id, actor, "error", str(exc))
        if isinstance(exc, HTTPException):
            raise
        raise _http_error(exc)

    _record_action_event(action_id, actor, "ok", None)
    return {"action_id": action_id, "ok": True, **result}


@router.post("/api/actions/{action_id}")
async def post_action(action_id: str, request: Request) -> Dict[str, Any]:
    if action_id not in ACTIONS:
        raise HTTPException(status_code=404, detail=f"unknown action '{action_id}'")
    if action_id in READ_ACTIONS:
        raise HTTPException(
            status_code=405, detail=f"'{action_id}' only reads: use GET", headers={"Allow": "GET"}
        )
    return await _run_action(action_id, request, await _args_from_request(request))


@router.get("/api/actions/{action_id}")
async def get_action(action_id: str, request: Request) -> Dict[str, Any]:
    """Run a read-only action; its arguments are the query string, bar the auth ``token``."""
    if action_id not in ACTIONS:
        raise HTTPException(status_code=404, detail=f"unknown action '{action_id}'")
    if action_id not in READ_ACTIONS:
        # A GET must never run a write, so a mistyped link or a prefetch moves nothing.
        raise HTTPException(
            status_code=405, detail=f"'{action_id}' changes things: use POST", headers={"Allow": "POST"}
        )
    args = {k: v for k, v in request.query_params.items() if k != _TOKEN_PARAM}
    return await _run_action(action_id, request, args)


@router.get("/api/capabilities")
async def get_capabilities() -> Dict[str, Any]:
    """Every registry action as a voice capability: a write sent to
    ``POST /api/actions/{id}`` (a ``READ_ACTIONS`` one is a read, ``GET`` with its
    arguments in the query), its arguments (the JSON body) declared by
    ``ARG_SCHEMAS`` and none otherwise. The connector only routes; the
    wording and the dispatch stay here."""
    return {
        "contract": CAPABILITY_CONTRACT,
        "domain": CAPABILITY_DOMAIN,
        "capabilities": [
            {
                "id": action_id,
                "kind": "read" if action_id in READ_ACTIONS else "write",
                "description": DESCRIPTIONS.get(action_id, ""),
                "method": "GET" if action_id in READ_ACTIONS else "POST",
                "path": f"/api/actions/{action_id}",
                "args": await ARG_SCHEMAS[action_id]() if action_id in ARG_SCHEMAS else _NO_ARGS_SCHEMA,
            }
            for action_id in ACTIONS
        ],
    }

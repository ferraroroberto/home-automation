"""Calling a local LLM hub: who is asking, and whether it serves the model.

Every hub request carries ``X-Client-Id`` (:func:`client_id`), so the hub's rows
name the feature that sent it. No hub serves every model, so a caller that names
one checks ``GET /v1/models`` first and skips a model the hub leaves out instead
of posting a request that can only be refused.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

# term-app-exempt: this repo's public name, which the hub attributes requests to
_REPO = "home-automation"


def client_id(feature: str) -> str:
    """The ``X-Client-Id`` value for one calling feature of this repo."""
    return f"{_REPO}/{feature}"


class ModelNotServedError(RuntimeError):
    """The hub's model list was read and does not include the requested model."""


async def ensure_model_served(
    base_url: str, model: str, *, client_id: str, timeout_s: float
) -> None:
    """Raise :class:`ModelNotServedError` when the hub does not list ``model``.

    A list that cannot be read confirms nothing either way: this returns, and the
    caller's own request reports the hub's state.

    Args:
        base_url: the hub's root URL (no ``/v1``).
        model: the id or alias about to be requested.
        client_id: the calling feature's ``X-Client-Id``, also named in the log.
        timeout_s: bound on the list request.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            # security-exempt: the hub base is the owner's own local-llm-hub address (loopback by default) passed in by the feature, never a caller's URL
            resp = await client.get(
                f"{base_url.rstrip('/')}/v1/models", headers={"X-Client-Id": client_id}
            )
        resp.raise_for_status()
        served = {row["id"] for row in resp.json()["data"]}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        logger.info(
            "ℹ️  %s: hub model list not read (%s) — model %r not confirmed",
            client_id, type(exc).__name__, model,
        )
        return
    if model not in served:
        logger.warning(
            "⚠️  %s: the hub does not serve model %r — call skipped", client_id, model
        )
        raise ModelNotServedError(f"the hub does not serve model {model!r}")

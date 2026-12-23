"""Home charger API: the live reading, and the three controls.

``GET /api/charger`` answers from a snapshot at most a minute old, shared with
the charger sampler. ``configured`` says whether a charger is set up;
``reading`` is null when it did not answer, which the page shows as unknown and
never as idle or 0 kW. The charger's address and hardware ids are not returned.

``POST /api/charger/control`` changes one setting and answers with the reading
taken after the charger confirmed it. The charger itself takes commands from
anyone on the LAN, so this is the only way in through the app and it depends on
``require_authenticated`` on top of the app-wide token gate.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, model_validator

from app.webapp.middleware import require_authenticated
from app.webapp.read_snapshot import ReadSnapshot
from app.webapp.routers._helpers import make_http_error_mapper
from src.devices.car import charger_client
from src.devices.car.charger_client import (
    ChargerCommandError,
    ChargerConfigError,
    ChargerReading,
    ChargerStatus,
    ChargerValueError,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# No tick: the charger sampler reads once a minute where the engines run, and
# elsewhere a read fetches when the value is older than that. The bound sits
# just under the sampler's interval so each of its ticks takes a new reading.
CHARGER_SNAPSHOT: ReadSnapshot[ChargerStatus] = ReadSnapshot(
    "charger",
    lambda: charger_client.fetch_status(),  # looked up per call, so tests can patch it
    max_age_s=55.0,
    tick_s=60.0,
    demand_window_s=0,
)

_http_error = make_http_error_mapper(ChargerConfigError, ChargerCommandError, noun="the charger")


class ChargerControlPayload(BaseModel):
    """Exactly one setting per call, so a failure says which one was not applied."""

    model_config = ConfigDict(extra="forbid")

    paused: Optional[StrictBool] = None
    dynamic: Optional[StrictBool] = None
    current_a: Optional[StrictInt] = None

    @model_validator(mode="after")
    def _one_setting(self) -> "ChargerControlPayload":
        if sum(value is not None for value in (self.paused, self.dynamic, self.current_a)) != 1:
            raise ValueError("send exactly one of paused, dynamic or current_a")
        return self


def _reading_dict(reading: ChargerReading) -> Dict[str, Any]:
    """The reading plus the derived flags the page reads instead of the state word."""
    return {**asdict(reading), "charging": reading.charging, "plugged_in": reading.plugged_in,
            "fault": reading.fault}


def _body(status: ChargerStatus) -> Dict[str, Any]:
    return {
        "configured": status.configured,
        "reading": _reading_dict(status.reading) if status.reading is not None else None,
    }


@router.get("/api/charger")
async def get_charger() -> Dict[str, Any]:
    """Whether a charger is set up and its latest reading, null when it did not answer."""
    status, snapshot = await CHARGER_SNAPSHOT.read()
    return {**_body(status), "snapshot": snapshot}


async def _apply(payload: ChargerControlPayload) -> ChargerReading:
    if payload.paused is not None:
        return await charger_client.set_paused(payload.paused)
    if payload.dynamic is not None:
        return await charger_client.set_dynamic(payload.dynamic)
    assert payload.current_a is not None  # the validator holds the payload to one setting
    return await charger_client.set_current(payload.current_a)


@router.post("/api/charger/control", dependencies=[Depends(require_authenticated)])
async def control_charger(payload: ChargerControlPayload) -> Dict[str, Any]:
    """Start or pause charging, set the current, or switch dynamic mode."""
    try:
        reading = await _apply(payload)
    except ChargerValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — mapped to the status that fits
        CHARGER_SNAPSHOT.invalidate()  # the outcome is not confirmed: read again
        raise _http_error(exc) from exc
    status = ChargerStatus(configured=True, reading=reading)
    CHARGER_SNAPSHOT.update(lambda _held: status)
    return _body(status)

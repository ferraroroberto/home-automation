"""Blind position presets, travel times and guided calibration.

The HTTP surface over :mod:`src.devices.tuya.blind_position` and
:mod:`src.devices.tuya.blind_timing`. ``GET /api/blinds/timing`` lists every
blind with its travel times and estimated position, ``PUT`` edits one,
``POST …/calibrate`` runs a calibration step, and
``POST /api/tuya/{id}/preset`` moves a blind ¼, ½ or ¾ down.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.devices.tuya.blind_position import (
    BlindSendError,
    CalibrationError,
    NotCalibratedError,
    presets,
)
from src.devices.tuya.blind_targets import blind_names
from src.devices.tuya.blind_timing import (
    BlindTiming,
    load_blind_timings,
    update_blind_timing,
)
from src.devices.tuya.tuya_client import TuyaConfigError
from src.safe_files.safe_redact import redact

router = APIRouter()


def _names() -> Dict[str, str]:
    try:
        return blind_names()
    except TuyaConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))


def _require_blind(device_id: str) -> None:
    if device_id not in _names():
        raise HTTPException(status_code=404, detail=f"not a blind: {device_id}")


def _card(device_id: str, name: str, timing: BlindTiming) -> Dict[str, Any]:
    estimate = presets.status(device_id)
    return {
        "device_id": device_id,
        "name": name,
        **asdict(timing),
        "position": None if estimate.position is None else round(estimate.position, 2),
        "moving": estimate.moving,
        "remaining_s": round(estimate.remaining_s, 1),
        "position_at": estimate.recorded_at,
        "unknown_reason": estimate.unknown_reason,
        "calibrating": presets.calibrating(device_id),
    }


@router.get("/api/blinds/timing")
async def get_blind_timing() -> Dict[str, Any]:
    names = _names()
    timings = load_blind_timings()
    return {
        "blinds": [
            _card(device_id, name, timings.get(device_id, BlindTiming()))
            for device_id, name in names.items()
        ]
    }


class TimingPayload(BaseModel):
    down_s: Optional[float] = None
    up_s: Optional[float] = None
    group: Optional[str] = None


@router.put("/api/blinds/timing/{device_id}")
async def put_blind_timing(device_id: str, payload: TimingPayload) -> Dict[str, Any]:
    """Edit one blind; only the fields sent change, and ``null`` clears a time."""
    _require_blind(device_id)
    try:
        update_blind_timing(device_id, payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await get_blind_timing()


class CalibratePayload(BaseModel):
    direction: Literal["down", "up"]
    step: Literal["start", "done", "cancel"]


@router.post("/api/blinds/timing/{device_id}/calibrate")
async def calibrate_blind(device_id: str, payload: CalibratePayload) -> Dict[str, Any]:
    _require_blind(device_id)
    try:
        if payload.step == "start":
            await presets.start_calibration(device_id, payload.direction)
        elif payload.step == "done":
            presets.finish_calibration(device_id, payload.direction)
        else:
            await presets.cancel_calibration(device_id)
    except BlindSendError as exc:
        raise HTTPException(status_code=502, detail=redact(exc))
    except CalibrationError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return await get_blind_timing()


class PresetPayload(BaseModel):
    preset: float


@router.post("/api/tuya/{device_id}/preset")
async def move_to_preset(device_id: str, payload: PresetPayload) -> Dict[str, Any]:
    """Start a preset move; the timed Stop follows in the background."""
    try:
        start = await presets.go_to(device_id, payload.preset)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except NotCalibratedError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except TuyaConfigError as exc:
        raise HTTPException(status_code=503, detail=redact(exc))
    except BlindSendError as exc:
        raise HTTPException(status_code=502, detail=redact(exc))
    return {"device_id": device_id, **asdict(start)}

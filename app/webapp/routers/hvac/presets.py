"""AC presets API: list, save, import, load, rename, overwrite, delete.

``GET /api/hvac/presets/{id}`` returns the export form, the same object
``POST /api/hvac/presets`` takes as ``settings``.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.webapp import hvac_preset_load
from src._schedule_store import StoreUnreadableError
from src.devices.hvac import hvac_presets as presets
from src.devices.hvac.display_names import load_display_names

logger = logging.getLogger(__name__)

router = APIRouter()


@contextmanager
def _errors() -> Iterator[None]:
    """Map the store's failures onto status codes, each with its own message."""
    try:
        yield
    except presets.PresetNotFoundError as exc:
        raise HTTPException(status_code=404, detail="no such preset") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except hvac_preset_load.UnitsUnreadableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (StoreUnreadableError, OSError) as exc:
        logger.warning("⚠️ AC presets: %s", exc)
        raise HTTPException(status_code=500, detail=f"AC presets could not be read or written: {exc}") from exc


class NewPreset(BaseModel):
    """A new preset: the settings in use, or an export passed as ``settings``."""

    name: Optional[str] = None
    settings: Optional[Dict[str, Any]] = None
    description: Optional[str] = None


class PresetChange(BaseModel):
    """What to change; an omitted field keeps its stored value."""

    name: Optional[str] = None
    #: An empty string clears it; an omitted field keeps it.
    description: Optional[str] = None
    settings: Optional[Dict[str, Any]] = None
    from_current: bool = False


def _summary(preset: presets.Preset) -> Dict[str, Any]:
    schedules = [e for entries in preset.settings.schedules.values() for e in entries]
    return {
        "id": preset.id,
        "name": preset.name,
        "description": preset.description,
        "saved_at": preset.saved_at,
        "automatic": preset.automatic,
        "units": len(set(preset.settings.rules) | set(preset.settings.schedules)),
        "schedules": sum(1 for entry in schedules if entry.enabled),
    }


def _listing() -> Dict[str, Any]:
    """Every preset, the loaded one, and whether the settings changed since."""
    store = presets.load_store()
    loaded = store.find(store.loaded_id)
    current = presets.settings_hash(presets.current_settings())
    return {
        "presets": [_summary(p) for p in store.presets],
        "loaded_id": loaded.id if loaded else None,
        "edited": loaded is not None and presets.settings_hash(loaded.settings) != current,
    }


def _result(result: hvac_preset_load.LoadResult) -> Dict[str, Any]:
    names = load_display_names()
    return {
        "engine_running": result.engine_running,
        "switches": [
            {
                "unit_id": s.unit.unit_id,
                "name": names.get(s.unit.unit_id) or s.unit.name,
                "action": s.action,
                "operation_mode": s.entry.operation_mode if s.entry.power else None,
                "failed": s.unit.unit_id in result.failed,
            }
            for s in result.switches
        ],
    }


@router.get("/api/hvac/presets")
async def list_presets() -> Dict[str, Any]:
    with _errors():
        return _listing()


@router.post("/api/hvac/presets")
async def create_preset(payload: NewPreset) -> Dict[str, Any]:
    with _errors():
        settings = None
        if payload.settings is not None:
            settings = presets.parse_settings(payload.settings)
        presets.create_preset(payload.name, settings, payload.description)
        return _listing()


@router.get("/api/hvac/presets/{preset_id}")
async def export_preset(preset_id: str) -> Dict[str, Any]:
    with _errors():
        preset = presets.load_store().get(preset_id)
        return {
            "label": preset.name,
            "description": preset.description,
            "saved_at": preset.saved_at,
            **preset.settings.to_json(),
        }


@router.put("/api/hvac/presets/{preset_id}")
async def change_preset(preset_id: str, payload: PresetChange) -> Dict[str, Any]:
    with _errors():
        settings = None
        if payload.settings is not None:
            settings = presets.parse_settings(payload.settings)
        presets.update_preset(
            preset_id,
            name=payload.name,
            description=payload.description,
            settings=settings,
            from_current=payload.from_current,
        )
        return _listing()


@router.delete("/api/hvac/presets/{preset_id}")
async def delete_preset(preset_id: str) -> Dict[str, Any]:
    with _errors():
        presets.delete_preset(preset_id)
        return _listing()


@router.get("/api/hvac/presets/{preset_id}/switches")
async def preview_load(preset_id: str) -> Dict[str, Any]:
    with _errors():
        return _result(await hvac_preset_load.preview(preset_id))


@router.post("/api/hvac/presets/{preset_id}/load")
async def load_preset(preset_id: str) -> Dict[str, Any]:
    with _errors():
        result = await hvac_preset_load.load(preset_id)
        return {**_listing(), **_result(result)}

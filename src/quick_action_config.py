"""Stream-Deck quick-action device bindings.

``app.webapp.actions_registry`` used to hardcode the Tuya plug device id and
the Home-Assistant climate entity bound to the ``plug_on``/``plug_off``/
``ac_on``/``ac_off`` quick actions directly in source — both values carry a
real room name, which is not fit for this public repo's tracked Python.
Moved here instead: persisted at gitignored ``config/quick_actions.json``
(the committed ``…sample.json`` carries empty placeholders), loaded once at
import time the same way ``src.webapp_config`` loads its own settings.

There is still no UI for re-pointing an action — edit the JSON file directly
if the bound device/entity changes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from src._schedule_store import read_json
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

QUICK_ACTIONS_PATH = CONFIG_DIR / "quick_actions.json"


class QuickActionConfigError(RuntimeError):
    """A quick action was invoked with no device/entity bound in config."""


@dataclass(frozen=True)
class QuickActionsConfig:
    """User-authored device bindings for the Stream Deck quick actions."""

    plug_device_id: str = ""
    ac_climate_entity: str = ""
    kitchen_blind_device_ids: Tuple[str, ...] = ()


def load_quick_actions_config(path: Optional[Path] = None) -> QuickActionsConfig:
    """Load the quick-actions config, falling back to empty (unbound) if absent."""
    target = Path(path) if path is not None else QUICK_ACTIONS_PATH
    raw = read_json(target, None)
    if raw is None:
        return QuickActionsConfig()
    return QuickActionsConfig(
        plug_device_id=str(raw.get("plug_device_id") or ""),
        ac_climate_entity=str(raw.get("ac_climate_entity") or ""),
        kitchen_blind_device_ids=_id_list(raw.get("kitchen_blind_device_ids")),
    )


def _id_list(value: object) -> Tuple[str, ...]:
    """A JSON list of device ids as a tuple, dropping blanks; anything else is unset."""
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


def require_plug_device_id(cfg: QuickActionsConfig) -> str:
    """Return the bound plug device id, or raise if unconfigured."""
    if not cfg.plug_device_id:
        raise QuickActionConfigError(
            "plug_device_id is not set — add it to config/quick_actions.json "
            "(see config/quick_actions.sample.json)."
        )
    return cfg.plug_device_id


def require_ac_climate_entity(cfg: QuickActionsConfig) -> str:
    """Return the bound climate entity id, or raise if unconfigured."""
    if not cfg.ac_climate_entity:
        raise QuickActionConfigError(
            "ac_climate_entity is not set — add it to config/quick_actions.json "
            "(see config/quick_actions.sample.json)."
        )
    return cfg.ac_climate_entity


def require_kitchen_blind_device_ids(cfg: QuickActionsConfig) -> Tuple[str, ...]:
    """Return the kitchen blind device ids, or raise if unconfigured."""
    if not cfg.kitchen_blind_device_ids:
        raise QuickActionConfigError(
            "kitchen_blind_device_ids is not set — add it to config/quick_actions.json "
            "(see config/quick_actions.sample.json)."
        )
    return cfg.kitchen_blind_device_ids


def missing_quick_action_keys(cfg: QuickActionsConfig) -> List[str]:
    """Names of the config keys that are unset (empty) in ``cfg``."""
    return [
        key
        for key in ("plug_device_id", "ac_climate_entity", "kitchen_blind_device_ids")
        if not getattr(cfg, key)
    ]


def warn_missing_quick_action_keys(
    cfg: QuickActionsConfig, path: Optional[Path] = None
) -> List[str]:
    """Log one warning naming each unset key so a gap shows at boot, not on a button press.

    Returns the missing key names (empty when fully configured). Never logs
    the values — the repo is public and they are household-identifying.
    """
    target = Path(path) if path is not None else QUICK_ACTIONS_PATH
    missing = missing_quick_action_keys(cfg)
    if missing:
        reason = "is absent" if not target.exists() else "has unset keys"
        logger.warning(
            "⚠️  config/%s %s — Stream Deck plug/AC/blind actions will fail until "
            "%s are set (see config/quick_actions.sample.json).",
            target.name, reason, ", ".join(missing),
        )
    return missing

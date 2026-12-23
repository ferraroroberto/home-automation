"""Owner settings for the Tesla sampler and the home charger, editable in the app.

A value saved from Settings wins; one never saved falls back to its ``.env``
key, then to the default. The file holds only what was saved, atomically, in
gitignored ``config/tesla_settings.json`` (committed ``…sample.json``). Every
reader loads it per use, so a save applies on the sampler's next tick.

Secrets are not settings: they stay in ``.env`` and the token file, and
:func:`credentials_set` says only whether each one is present.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from dotenv import load_dotenv

from src._atomic_json import write_json_atomic
from src._env import _env_bool, _env_float, _env_int
from src._schedule_store import read_json
from src.devices.car import tesla_auth
from src.runtime_files import CONFIG_DIR

logger = logging.getLogger(__name__)

DEFAULT_PATH = CONFIG_DIR / "tesla_settings.json"

#: Lowest and highest accepted value per number; the page's inputs use them too.
LIMITS: Dict[str, Tuple[float, float]] = {
    "active_interval_s": (60, 3600),
    "idle_interval_s": (60, 21600),
    "usable_kwh": (10, 200),
    "home_radius_m": (50, 2000),
    "budget_share": (0.1, 1.0),
}
_WHOLE_NUMBERS = frozenset({"active_interval_s", "idle_interval_s"})


@dataclass(frozen=True)
class TeslaSettings:
    """What the owner can change. ``budget_share`` is a fraction of the free allowance."""

    enabled: bool = False
    active_interval_s: int = 240
    idle_interval_s: int = 1800
    usable_kwh: float = 60.0
    home_radius_m: float = 150.0
    budget_share: float = 0.8
    #: The home charger's make and model; empty when it is not known.
    home_charger: str = "V2C Trydan"


def _number(name: str, value: Any) -> float:
    """``value`` as an accepted number for ``name``, or :class:`ValueError`."""
    low, high = LIMITS[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be between {low:g} and {high:g}")
    return int(value) if name in _WHOLE_NUMBERS else float(value)


def _from_env() -> Dict[str, Any]:
    """The ``.env`` value of each setting that has a key, held inside its limits."""
    load_dotenv(override=True)
    default = TeslaSettings()
    numbers = {
        "active_interval_s": _env_int("TESLA_ACTIVE_INTERVAL_S", default.active_interval_s),
        "idle_interval_s": _env_int("TESLA_IDLE_INTERVAL_S", default.idle_interval_s),
        "usable_kwh": _env_float("TESLA_USABLE_KWH", default.usable_kwh),
        "home_radius_m": _env_float("TESLA_HOME_RADIUS_M", default.home_radius_m),
    }
    clamped = {name: min(max(value, LIMITS[name][0]), LIMITS[name][1]) for name, value in numbers.items()}
    return {"enabled": _env_bool("TESLA_SAMPLER_ENABLED", default.enabled), **clamped}


def _saved(path: Path) -> Dict[str, Any]:
    raw = read_json(path, None)
    return raw if isinstance(raw, dict) else {}


def load_tesla_settings(path: Optional[Path] = None) -> TeslaSettings:
    """The settings in force.

    Raises :class:`~src._schedule_store.StoreUnreadableError` when the file
    exists but cannot be read: the sampler then skips its read rather than
    act on settings the owner did not choose.
    """
    saved = _saved(Path(path) if path is not None else DEFAULT_PATH)
    values = _from_env()
    for name in LIMITS:
        if name not in saved:
            continue
        try:
            values[name] = _number(name, saved[name])
        except ValueError as exc:
            logger.warning("⚠️ Ignoring a saved Tesla setting: %s", exc)
    if isinstance(saved.get("enabled"), bool):
        values["enabled"] = saved["enabled"]
    if isinstance(saved.get("home_charger"), str):
        values["home_charger"] = saved["home_charger"].strip()
    return TeslaSettings(**values)


def save_tesla_settings(changes: Mapping[str, Any], path: Optional[Path] = None) -> TeslaSettings:
    """Save ``changes`` over what is stored and return the settings now in force.

    Accepts ``enabled`` and the numbers in :data:`LIMITS`. One refused value
    raises :class:`ValueError` and saves nothing.
    """
    target = Path(path) if path is not None else DEFAULT_PATH
    accepted: Dict[str, Any] = {}
    for name, value in changes.items():
        if name == "enabled":
            if not isinstance(value, bool):
                raise ValueError("enabled must be true or false")
            accepted[name] = value
        elif name in LIMITS:
            accepted[name] = _number(name, value)
        else:
            raise ValueError(f"unknown setting: {name}")
    if accepted:
        write_json_atomic(target, {**_saved(target), **accepted})
        logger.info("💾 Saved Tesla settings: %s", ", ".join(sorted(accepted)))
    return load_tesla_settings(target)


def credentials_set() -> Dict[str, bool]:
    """Whether each secret the car needs is present. Never the value."""
    config = tesla_auth.load_app_config()
    return {
        "client_id": bool(config.client_id),
        "client_secret": bool(config.client_secret),
        "login": tesla_auth.load_tokens(config.tokens_path) is not None,
    }

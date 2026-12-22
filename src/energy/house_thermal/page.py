"""Write the results as one self-contained page: ranking, loss paths, accuracy and the what-if."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_ASSETS = Path(__file__).resolve().parents[3] / "assets" / "house_model"
ENGINE = _ASSETS / "thermal_engine.js"
_TEMPLATE = _ASSETS / "thermal_template.html"
_DATA_SLOT = "__HOUSE_THERMAL__"
_ENGINE_SLOT = "/*__THERMAL_ENGINE__*/"


def render_page(report: dict[str, Any]) -> str:
    """The page's HTML. It loads nothing from the network."""
    page = _TEMPLATE.read_text(encoding="utf-8").replace(_ENGINE_SLOT, ENGINE.read_text(encoding="utf-8"))
    # A "</script>" inside a name would otherwise end the script block early.
    return page.replace(_DATA_SLOT, json.dumps(report, ensure_ascii=False).replace("<", "\\u003c"))

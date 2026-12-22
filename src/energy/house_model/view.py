"""Write the geometry as one self-contained page with a 3D view, for a check by eye."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.energy.house_model.polygons import triangulate

_TEMPLATE = Path(__file__).resolve().parents[3] / "assets" / "house_model" / "view_template.html"
_DATA_SLOT = "__HOUSE_GEOMETRY__"


def render_view(geometry: dict[str, Any]) -> str:
    """The page's HTML. It loads nothing from the network."""
    rooms = [{**room, "floor_triangles": triangulate(room["floor_polygon"])} for room in geometry["rooms"]]
    data = json.dumps({**geometry, "rooms": rooms}, ensure_ascii=False)
    # A "</script>" inside a name would otherwise end the script block early.
    return _TEMPLATE.read_text(encoding="utf-8").replace(_DATA_SLOT, data.replace("<", "\\u003c"))

"""Build the house model: ``python -m src.energy.house_model --cloud <scan.ply> --areas <rooms.csv>``.

Reads the private plan file and the phone scan, writes ``house_geometry.json`` and
``house_view.html`` next to the plan. The scan files are only read. Exit code 0 when
no check failed, 1 when one did, 2 when an input could not be used.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Optional, Sequence

from src._atomic_json import atomic_write_bytes, write_json_atomic
from src.energy.house_model.build import build_geometry
from src.energy.house_model.capture import (
    CaptureError,
    read_point_cloud,
    read_room_areas,
)
from src.energy.house_model.plan import PlanError, load_plan
from src.energy.house_model.view import render_view

logger = logging.getLogger(__name__)

_REPO = Path(__file__).resolve().parents[3]
# Gitignored, so the measurements of a real home cannot reach the public repo.
_PRIVATE = _REPO / "_local"
_MARKS = {"pass": "✅", "fail": "❌", "unknown": "⚠️"}


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the build and log one line per check."""
    parser = argparse.ArgumentParser(prog="python -m src.energy.house_model", description=__doc__.split("\n")[0])
    parser.add_argument("--plan", type=Path, default=_PRIVATE / "house_model" / "plan.json")
    parser.add_argument("--cloud", type=Path, help="the scan's point cloud (binary PLY)")
    parser.add_argument("--areas", type=Path, help="the scan app's room table (CSV)")
    parser.add_argument("--out", type=Path, help="output folder; the plan's own folder by default")
    args = parser.parse_args(argv)
    out = (args.out or args.plan.parent).resolve()
    if out.is_relative_to(_REPO) and not out.is_relative_to(_PRIVATE):
        logger.error("❌ %s is inside the repo but not in _local/, so the model could be committed.", out)
        return 2
    try:
        geometry = build_geometry(
            load_plan(args.plan),
            read_point_cloud(args.cloud) if args.cloud else None,
            read_room_areas(args.areas) if args.areas else None,
        )
    except (OSError, PlanError, CaptureError) as err:
        logger.error("❌ %s", err)
        return 2
    write_json_atomic(out / "house_geometry.json", geometry)
    atomic_write_bytes(out / "house_view.html", render_view(geometry).encode("utf-8"))
    for check in geometry["checks"]:
        logger.info("%s %s: %s (%s)", _MARKS[check["result"]], check["check"], check["result"], check["detail"])
    logger.info("ℹ️ Wrote house_geometry.json and house_view.html to %s", out)
    return 1 if any(check["result"] == "fail" for check in geometry["checks"]) else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())

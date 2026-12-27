"""The ``app`` folder must stay a regular package.

Without ``app/__init__.py`` it is a namespace package, and any module or package
named ``app`` later on ``sys.path`` replaces it, so every ``import app.webapp``
fails.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from src.no_window import NO_WINDOW

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_a_foreign_app_module_on_the_path_does_not_shadow_the_repo(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", "import app.webapp"],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(tmp_path), os.environ.get("PYTHONPATH", "")))},
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=NO_WINDOW,
    )

    assert result.returncode == 0, result.stderr

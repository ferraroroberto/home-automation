"""A test run keeps the app's file handlers out of the checkout's live logs."""

from __future__ import annotations

import logging
from pathlib import Path

from app.webapp.server import create_app

LIVE_LOG_DIR = Path(__file__).resolve().parents[3] / "webapp"


def test_no_log_handler_writes_under_the_live_log_folder():
    create_app()
    loggers = [logging.getLogger(), *map(logging.getLogger, list(logging.root.manager.loggerDict))]
    live = sorted(
        {
            handler.baseFilename
            for log in loggers
            for handler in log.handlers
            if isinstance(handler, logging.FileHandler)
            and Path(handler.baseFilename).resolve().is_relative_to(LIVE_LOG_DIR)
        }
    )
    assert not live, f"the test run logs into the live files: {live}"

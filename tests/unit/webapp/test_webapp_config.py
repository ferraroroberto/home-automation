"""Unit tests for :mod:`src.webapp_config` — the webapp port, remote-access setting and auth store."""

from __future__ import annotations

from pathlib import Path

import pytest

from src._schedule_store import StoreUnreadableError
from src.webapp_config import WebappConfig, load_webapp_config, save_webapp_config


def test_load_missing_file_is_defaults(tmp_path: Path) -> None:
    assert load_webapp_config(tmp_path / "absent.json") == WebappConfig()


def test_save_load_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "webapp_config.json"
    save_webapp_config(WebappConfig(port=9000, remote_access=False, auth_token="tok"), path)
    cfg = load_webapp_config(path)
    assert cfg.port == 9000 and cfg.remote_access is False and cfg.auth_token == "tok"


def test_remote_access_is_on_unless_the_config_turns_it_off(tmp_path: Path) -> None:
    path = tmp_path / "webapp_config.json"
    assert load_webapp_config(path).remote_access is True
    path.write_text('{"port": 9000, "host": "127.0.0.1"}', encoding="utf-8")
    # A leftover "host" key no longer picks the bind; only remote_access does.
    assert load_webapp_config(path).remote_access is True
    path.write_text('{"remote_access": false}', encoding="utf-8")
    assert load_webapp_config(path).remote_access is False


def test_out_of_range_port_raises(tmp_path: Path) -> None:
    """A config that parses but carries an invalid port fails loud (#593)."""
    path = tmp_path / "webapp_config.json"
    path.write_text('{"port": 99999}', encoding="utf-8")
    with pytest.raises(ValueError, match="port out of range"):
        load_webapp_config(path)


def test_unreadable_file_raises_instead_of_returning_defaults(tmp_path: Path) -> None:
    """Issue #692: corrupt content must not look like "no config saved yet" —
    a caller that patches and saves this return value whole would otherwise
    save the defaults back over a real ``auth_token``/``auth_password``."""
    path = tmp_path / "webapp_config.json"
    path.write_text("{ not json", encoding="utf-8")
    with pytest.raises(StoreUnreadableError):
        load_webapp_config(path)


def test_server_defaults_to_hypercorn_round_trips_and_rejects_unknown_values(tmp_path: Path) -> None:
    path = tmp_path / "webapp_config.json"
    assert load_webapp_config(path).server == "hypercorn"
    save_webapp_config(WebappConfig(server="uvicorn"), path)
    assert load_webapp_config(path).server == "uvicorn"
    path.write_text('{"server": "gunicorn"}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_webapp_config(path)

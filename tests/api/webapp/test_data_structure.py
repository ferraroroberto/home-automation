"""``GET /api/schema``: every database listed, structure only, nothing written."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import telemetry
from src._sqlite import connect
from src.devices.car import tesla_history
from src.energy.meters import energy_history
from src.network import network_history, network_survey

_IDS = ["energy", "telemetry", "network", "survey", "tesla", "usage"]
# A value stored in a row: the reply must never carry it.
_ROW_VALUE = "row-value-that-must-stay-in-the-file"


def test_schema_lists_every_database_without_rows_or_new_files(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "stores-never-named"
    folder.mkdir()
    for module, name in (
        (energy_history, "energy"),
        (telemetry, "telemetry"),
        (network_history, "network"),
        (network_survey, "survey"),
        (tesla_history, "tesla"),
    ):
        monkeypatch.setattr(module, "DEFAULT_DB_PATH", folder / f"{name}.sqlite3")
    monkeypatch.setenv("USAGE_LOG_DB_PATH", str(folder / "usage.sqlite3"))
    # WAL, like the app's own stores, and closed: no -wal or -shm is left, which
    # is the state a careless read would write them into.
    with connect(folder / "energy.sqlite3") as conn:
        conn.execute("CREATE TABLE samples (ts INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO samples (note) VALUES (?)", (_ROW_VALUE,))
        conn.commit()
    before = sorted(path.name for path in folder.iterdir())
    assert before == ["energy.sqlite3"]

    response = client.get("/api/schema")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    databases = {entry["id"]: entry for entry in response.json()["databases"]}
    assert list(databases) == _IDS
    assert databases["energy"]["state"] == "ok"
    assert [table["name"] for table in databases["energy"]["tables"]] == ["samples"]
    for missing in _IDS[1:]:
        assert (databases[missing]["state"], databases[missing]["reason"]) == ("unknown", "missing")
    assert _ROW_VALUE not in response.text
    assert folder.name not in response.text  # no file path either
    assert sorted(path.name for path in folder.iterdir()) == before

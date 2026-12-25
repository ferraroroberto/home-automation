"""API smoke for the display-only GPS watch in People and the locator."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Optional

import pytest
from fastapi.testclient import TestClient

import app.webapp.presence_ha_refresher as refresher
from app.webapp.presence_refresher import PresenceDiagnosticsCache
from src.presence.ha_watch import HaReading
from src.presence.presence_client import PresenceEntity

TRACKER = "device_tracker.example_watch_location"


def _watch(*, age_min: float = 1, fixed: bool = True, at_home: Optional[bool] = True) -> PresenceEntity:
    entity = PresenceEntity(
        entity_id=TRACKER,
        name="Example Watch",
        model=None,
        device_class="Watch",
        latitude=10.0 if fixed else None,
        longitude=20.0 if fixed else None,
        horizontal_accuracy_m=25.0 if fixed else None,
        last_seen=datetime.now(timezone.utc) - timedelta(minutes=age_min) if fixed else None,
        battery_level_pct=64,
        battery_status=None,
    )
    return replace(entity, at_home=at_home if fixed else None)


def _serve(monkeypatch: pytest.MonkeyPatch, entity: PresenceEntity, status: str = "ok") -> None:
    monkeypatch.setattr(
        refresher, "_CACHE", refresher.HaWatchCache(readings=[HaReading(entity, status)])
    )


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Temp stores, and a Find My source that is broken throughout."""
    import src.presence.presence_display_names as pdn
    import src.presence.presence_hidden as ph
    import src.presence.presence_places as pp
    import src.presence.presence_roles as pr

    monkeypatch.setattr(pdn, "DEFAULT_PATH", tmp_path / "names.json")
    monkeypatch.setattr(pr, "DEFAULT_PATH", tmp_path / "roles.json")
    monkeypatch.setattr(ph, "DEFAULT_PATH", tmp_path / "hidden.json")
    monkeypatch.setattr(pp, "PLACES_PATH", tmp_path / "places.json")

    broken = PresenceDiagnosticsCache(
        entities=[], refreshed_at=datetime.now(timezone.utc), available=False, reason="2fa_required"
    )
    for module in ("presence", "presence_locate"):
        monkeypatch.setattr(f"app.webapp.routers.presence.{module}.get_cache", lambda: broken)


def _listed(client: TestClient) -> dict:
    body = client.get("/api/presence").json()
    return next(e for e in body["entities"] if e["entity_id"] == TRACKER)


def test_the_watch_is_listed_while_find_my_is_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _watch())

    item = _listed(client)

    assert item["source"] == "home_assistant"
    assert item["source_status"] == "ok"
    assert (item["latitude"], item["longitude"]) == (10.0, 20.0)
    assert item["horizontal_accuracy_m"] == 25.0
    assert item["battery_level_pct"] == 64
    assert item["last_seen"]
    assert item["at_home"] is True
    assert item["current_place"] == "Home"


@pytest.mark.parametrize(
    ("age_min", "status", "stale"),
    [(15, "ok", False), (31, "ok", True), (1, "unreachable", True)],
)
def test_the_watch_has_its_own_stale_threshold(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, age_min: int, status: str, stale: bool
) -> None:
    _serve(monkeypatch, _watch(age_min=age_min), status)

    assert _listed(client)["stale"] is stale


def test_name_role_and_hidden_apply_to_the_watch(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(monkeypatch, _watch())
    for path, body in (
        ("entity-display-name", {"display_name": "Robin"}),
        ("role", {"role": "kid"}),
        ("entity-hidden", {"hidden": True}),
    ):
        assert client.put(f"/api/presence/{path}", json={"entity_id": TRACKER, **body}).status_code == 200

    item = _listed(client)

    assert (item["display_name"], item["role"], item["hidden"]) == ("Robin", "kid", True)


@pytest.mark.parametrize(
    ("who", "lang", "speech"),
    [
        ("Robin", "en", "Robin is home, last seen 1 minute ago."),
        ("kid", "en", "Robin is home, last seen 1 minute ago."),
        ("Robin", "es", "Robin está en casa, visto por última vez hace un minuto."),
        ("kid", "es", "Robin está en casa, visto por última vez hace un minuto."),
    ],
)
def test_locate_finds_the_watch_by_name_and_role(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, who: str, lang: str, speech: str
) -> None:
    _serve(monkeypatch, _watch())
    client.put("/api/presence/entity-display-name", json={"entity_id": TRACKER, "display_name": "Robin"})
    client.put("/api/presence/role", json={"entity_id": TRACKER, "role": "kid"})

    body = client.get("/api/presence/locate", params={"who": who, "lang": lang}).json()

    assert body["entity_id"] == TRACKER
    assert body["speech"] == speech


@pytest.mark.parametrize("endpoint", ["locate", "eta"])
def test_a_watch_with_no_fix_gets_its_own_sentence(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    _serve(monkeypatch, _watch(fixed=False), "unreachable")
    client.put("/api/presence/role", json={"entity_id": TRACKER, "role": "kid"})

    body = client.get(f"/api/presence/{endpoint}", params={"who": "kid"}).json()

    assert body["speech"] == "I can't get a position from Example Watch's watch right now."


def test_with_no_watch_configured_the_payload_has_no_watch(client: TestClient) -> None:
    body = client.get("/api/presence").json()

    assert [e for e in body["entities"] if e.get("source") == "home_assistant"] == []

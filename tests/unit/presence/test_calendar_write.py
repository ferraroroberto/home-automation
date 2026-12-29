"""This app's use of the vendored Google client: marker, token choice, failures.

Every Google object is a fake and every token a made-up file in ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.devices import actuation_guard
from src.google_oauth import CalendarClient, carries_marker
from src.presence import calendar_write


class _FakeService:
    """The one Calendar call this app makes: ``events().insert(...).execute()``."""

    def __init__(self, error: Exception | None = None) -> None:
        self.inserted: list[dict[str, Any]] = []
        self._error = error

    def events(self) -> "_FakeService":
        return self

    def insert(self, *, calendarId: str, body: dict[str, Any]) -> "_FakeService":
        self.inserted.append({"calendarId": calendarId, "body": body})
        return self

    def execute(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return {"id": "evt1", **self.inserted[-1]["body"]}


def _client(service: _FakeService, tmp_path: Path) -> CalendarClient:
    return CalendarClient(service, app=calendar_write.APP_NAME, backup_root=tmp_path)


@pytest.fixture
def token_paths(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    new, old = tmp_path / "google_calendar_token.json", tmp_path / "calendar_write_token.json"
    monkeypatch.setattr(calendar_write, "TOKEN_PATH", new)
    monkeypatch.setattr(calendar_write, "LEGACY_TOKEN_PATH", old)
    return new, old


def test_a_new_event_carries_the_fleet_marker(tmp_path: Path) -> None:
    service = _FakeService()

    created = calendar_write.insert_event(
        {"summary": "synthetic"}, client=_client(service, tmp_path)
    )

    body = service.inserted[0]["body"]
    assert service.inserted[0]["calendarId"] == "primary"
    assert carries_marker(body) and carries_marker(created)
    # term-app-exempt: this app's fixed identifier
    assert body["extendedProperties"]["private"]["fleet_app"] == "home-automation"


def test_a_failed_insert_never_repeats_googles_text(tmp_path: Path) -> None:
    service = _FakeService(error=RuntimeError("quotes the event summary"))

    with pytest.raises(calendar_write.CalendarWriteError) as raised:
        calendar_write.insert_event({"summary": "synthetic"}, client=_client(service, tmp_path))

    assert "quotes" not in str(raised.value)
    assert "RuntimeError" in str(raised.value)


def test_an_insert_on_the_real_calendar_is_refused_under_no_actuate(monkeypatch) -> None:
    monkeypatch.setattr(calendar_write, "_build_client", lambda: pytest.fail("built a real client"))

    with pytest.raises(actuation_guard.ActuationBlocked):
        calendar_write.insert_event({"summary": "synthetic"})


def test_with_no_token_the_failure_names_the_consent(
    token_paths, device_writes_allowed
) -> None:
    with pytest.raises(calendar_write.CalendarWriteError, match="consent"):
        calendar_write.insert_event({"summary": "synthetic"})


def test_the_old_token_writes_only_until_the_new_one_exists(token_paths) -> None:
    new, old = token_paths
    assert calendar_write.write_token_path() == new  # neither: report the new one as missing

    old.write_text(json.dumps({}), encoding="utf-8")
    assert calendar_write.write_token_path() == old

    new.write_text(json.dumps({}), encoding="utf-8")
    assert calendar_write.write_token_path() == new


def test_the_consent_command_writes_the_token_the_app_reads() -> None:
    relative = calendar_write.TOKEN_PATH.relative_to(calendar_write.CONFIG_DIR.parent)

    assert "--token " + "\\".join(relative.parts) + " " in calendar_write.CONSENT_COMMAND
    assert calendar_write.CONSENT_COMMAND.endswith("--scope calendar.events")

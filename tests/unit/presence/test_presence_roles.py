from __future__ import annotations

from src.presence.presence_roles import (
    load_presence_roles,
    resolve_person,
    set_presence_role,
)


def test_presence_role_store_roundtrips(tmp_path) -> None:
    path = tmp_path / "presence_roles.json"

    set_presence_role("leo", "dad", path=path)
    set_presence_role("ana", "mom", path=path)

    assert load_presence_roles(path=path) == {"leo": "dad", "ana": "mom"}

    set_presence_role("leo", "", path=path)
    assert load_presence_roles(path=path) == {"ana": "mom"}


def test_resolve_person_matches_role_case_insensitively() -> None:
    result = resolve_person(
        "Dad",
        roles={"leo": "dad", "ana": "mom"},
        display_names={},
        known_ids=["leo", "ana"],
        known_names={},
    )
    assert result == "leo"


def test_resolve_person_matches_display_name_when_no_role() -> None:
    result = resolve_person(
        "leo",
        roles={},
        display_names={"iphone-123": "Leo"},
        known_ids=["iphone-123"],
        known_names={},
    )
    assert result == "iphone-123"


def test_resolve_person_matches_raw_known_name_or_id() -> None:
    result = resolve_person(
        "iphone-123",
        roles={},
        display_names={},
        known_ids=["iphone-123"],
        known_names={"iphone-123": "Leo's iPhone"},
    )
    assert result == "iphone-123"

    result = resolve_person(
        "Leo's iPhone",
        roles={},
        display_names={},
        known_ids=["iphone-123"],
        known_names={"iphone-123": "Leo's iPhone"},
    )
    assert result == "iphone-123"


def test_resolve_person_matches_role_kinship_variants() -> None:
    """Whisper-heard variants of the configured role must resolve (#446)."""

    roles = {"leo": "dad", "ana": "mom"}
    for spoken in ("mum", "mummy", "mommy", "mama", "mamá", "mami"):
        assert (
            resolve_person(spoken, roles=roles, display_names={}, known_ids=[], known_names={})
            == "ana"
        ), spoken
    for spoken in ("daddy", "papa", "papá", "papi"):
        assert (
            resolve_person(spoken, roles=roles, display_names={}, known_ids=[], known_names={})
            == "leo"
        ), spoken


def test_resolve_person_matches_variant_stored_role() -> None:
    """A role stored as a variant ("papá") meets the spoken canonical ("dad")."""

    roles = {"leo": "papá"}
    for spoken in ("dad", "papa", "daddy"):
        assert (
            resolve_person(spoken, roles=roles, display_names={}, known_ids=[], known_names={})
            == "leo"
        ), spoken


def test_resolve_person_tolerates_doubled_letters_and_accents() -> None:
    """"Anna" ↔ "Ana" and accent-insensitive name matching (#446)."""

    result = resolve_person(
        "Anna",
        roles={},
        display_names={"iphone-123": "Ana"},
        known_ids=["iphone-123"],
        known_names={},
    )
    assert result == "iphone-123"

    result = resolve_person(
        "Ramon",
        roles={},
        display_names={},
        known_ids=["iphone-456"],
        known_names={"iphone-456": "Ramón"},
    )
    assert result == "iphone-456"


def test_resolve_person_returns_none_when_no_match() -> None:
    result = resolve_person(
        "grandma",
        roles={"leo": "dad"},
        display_names={},
        known_ids=["leo"],
        known_names={},
    )
    assert result is None

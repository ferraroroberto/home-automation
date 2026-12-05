"""The PWA's shared shells and tokens stay in their one place.

``view-state.js`` owns the "load and poll while on one tab" gate
(``createTabPollGate``) and ``sheet.js`` owns the dialog shell (×, backdrop,
Esc, focus return). A module that hand-writes either drifts from the shared
one — two dialogs once lost focus return that way — so these scans fail the
moment a copy appears.

``styles/base.css`` owns the token block the vendored stylesheets read: a
``var()`` with no fallback computes to nothing when undefined, so a pressed row
draws no fill and no error says why.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List

import pytest

STATIC = Path(__file__).resolve().parents[1] / "app" / "webapp" / "static"

# Modules that legitimately talk to <dialog> directly: the feature-detect
# itself, the shell built on it, and the Promise-returning confirm prompt.
DIALOG_PRIMITIVE_USERS = {"dialog.js", "sheet.js", "confirm.js"}
SHEET_OWNERS = {"sheet.js", "confirm.js"}

# `createPoller(load)` followed by an `on*Tab` that is exactly
# "load(); schedule(POLL_MS)" on one tab, else "schedule(0)".
HAND_WRITTEN_POLL_GATE = re.compile(
    r"createPoller\((?P<load>\w+)\)[\s\S]*?"
    r"if \(tab === [^)]+\) \{\s*(?P=load)\(\);\s*schedule\(POLL_MS\);\s*"
    r"\} else \{\s*schedule\(0\);\s*\}"
)
BACKDROP_CLICK = re.compile(r"ev\.target === [\w.]*[dD]ialog\b")
DIALOG_PRIMITIVE_IMPORT = re.compile(r"\b(?:openDialog|closeDialog)\b")


def _modules() -> List[Path]:
    return [
        path
        for path in sorted(STATIC.rglob("*.js"))
        if "_vendored" not in path.parts and "vendor" not in path.parts
    ]


def test_no_hand_written_tab_poll_gate() -> None:
    offenders = [
        str(path.relative_to(STATIC))
        for path in _modules()
        if HAND_WRITTEN_POLL_GATE.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "hand-written load-and-poll tab gate; use createTabPollGate: " + ", ".join(offenders)
    )


def test_dialogs_go_through_sheet() -> None:
    offenders = [
        str(path.relative_to(STATIC))
        for path in _modules()
        if path.name not in DIALOG_PRIMITIVE_USERS
        and DIALOG_PRIMITIVE_IMPORT.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "openDialog/closeDialog used outside the shared shell; build on sheet(): "
        + ", ".join(offenders)
    )


def test_no_hand_wired_backdrop_close() -> None:
    offenders = [
        str(path.relative_to(STATIC))
        for path in _modules()
        if path.name not in SHEET_OWNERS
        and BACKDROP_CLICK.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "hand-wired dialog backdrop close; sheet() owns it: " + ", ".join(offenders)
    )


# Formatters that format.js owns: a second `function <name>` elsewhere drifts
# (the Car card and the network list once printed "5 min ago" and "5m ago").
SHARED_FORMATTERS = ("trimNum", "fmtAgo")


def test_shared_formatters_have_one_home() -> None:
    offenders = [
        f"{path.relative_to(STATIC)}: {name}"
        for path in _modules()
        if path.name != "format.js"
        for name in SHARED_FORMATTERS
        if re.search(rf"\bfunction\s+{name}\b", path.read_text(encoding="utf-8"))
    ]
    assert not offenders, "formatter re-typed outside format.js; import it: " + ", ".join(offenders)


def _tokens(selector: str) -> dict[str, str]:
    """Custom properties of the first top-level ``selector`` block in base.css."""
    css = (STATIC / "styles" / "base.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    block = re.search(rf"^{re.escape(selector)}\s*\{{(.*?)^\}}", css, flags=re.S | re.M)
    assert block, f"no {selector} block in base.css"
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block.group(1)))


def _resolve(tokens: dict[str, str], name: str) -> str:
    value = tokens.get(name, "").strip()
    alias = re.fullmatch(r"var\((--[\w-]+)\)", value)
    return _resolve(tokens, alias.group(1)) if alias else value


@pytest.mark.parametrize(("theme", "card_2"), [("light", "#f6f8fa"), ("dark", "#21262d")])
def test_vendored_component_tokens_are_defined(theme: str, card_2: str) -> None:
    tokens = _tokens(":root")
    if theme == "dark":
        tokens |= _tokens('[data-theme="dark"]')
    assert _resolve(tokens, "--card-2") == card_2
    assert _resolve(tokens, "--measure") == "772px"

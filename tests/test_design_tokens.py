"""The app's token block supplies what the vendored stylesheets read.

A vendored component takes its tokens from the adopting app: ``var(--card-2)``
with no fallback computes to nothing when undefined, so a pressed row draws no
fill and no error says why.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_BASE_CSS = Path(__file__).resolve().parents[1] / "app" / "webapp" / "static" / "styles" / "base.css"


def _tokens(selector: str) -> dict[str, str]:
    """Custom properties of the first top-level ``selector`` block in base.css."""
    css = re.sub(r"/\*.*?\*/", "", _BASE_CSS.read_text(encoding="utf-8"), flags=re.S)
    block = re.search(rf"^{re.escape(selector)}\s*\{{(.*?)^\}}", css, flags=re.S | re.M)
    assert block, f"no {selector} block in base.css"
    return dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block.group(1)))


def _resolve(tokens: dict[str, str], name: str) -> str:
    value = tokens.get(name, "").strip()
    alias = re.fullmatch(r"var\((--[\w-]+)\)", value)
    return _resolve(tokens, alias.group(1)) if alias else value


@pytest.mark.parametrize(
    ("theme", "card_2"),
    [("light", "#f6f8fa"), ("dark", "#21262d")],
)
def test_vendored_component_tokens_are_defined(theme: str, card_2: str) -> None:
    tokens = _tokens(":root")
    if theme == "dark":
        tokens |= _tokens('[data-theme="dark"]')
    assert _resolve(tokens, "--card-2") == card_2
    assert _resolve(tokens, "--measure") == "772px"

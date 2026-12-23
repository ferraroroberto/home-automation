"""The shell and ``/static/js-bundle/*`` over the vendored module bundle.

Before the background build lands the page asks for the whole source module
graph in one round trip through preload links; once it lands the entry script
and the links name the bundle, and a chunk answers with the immutable header.
"""

from __future__ import annotations

import re
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from app.webapp.routers import _helpers
from src.js_bundle import JsBundle

_FLEET = _helpers.BUILD_INFO.fleet_hash
_PRELOAD = re.compile(r'<link rel="modulepreload" href="([^"]+)"')
_ENTRY_SCRIPT = re.compile(r'<script type="module" src="([^"]+)"')


@pytest.fixture
def landed_bundle(monkeypatch: pytest.MonkeyPatch) -> Iterator[JsBundle]:
    """A bundle as the build would leave it: one entry chunk and its map."""
    bundle = JsBundle(
        files={
            "main.js": (b"console.log('bundled');", "text/javascript; charset=utf-8"),
            "main.js.map": (b"{}", "application/json"),
        },
        entries={"main.js": "main.js"},
        imports={"main.js": []},
    )
    monkeypatch.setattr(_helpers.JS_BUNDLE, "bundle", bundle)
    yield bundle


def test_shell_preloads_the_whole_source_graph_before_the_bundle_lands(client: TestClient) -> None:
    html = client.get("/").text
    links = _PRELOAD.findall(html)

    assert f"/static/main.js?v={_FLEET}" in links
    assert f"/static/shared/state.js?v={_FLEET}" in links
    assert len(links) > 50
    assert _ENTRY_SCRIPT.findall(html) == [f"/static/main.js?v={_FLEET}"]
    assert "@modulepreload" not in html


def test_shell_names_the_bundle_once_it_lands(client: TestClient, landed_bundle: JsBundle) -> None:
    html = client.get("/").text
    stamp = f"/static/js-bundle/main.js?v={_FLEET}"

    # Import depth 1: the one entry file, preloaded and run, imports no other file.
    assert _PRELOAD.findall(html) == [stamp]
    assert _ENTRY_SCRIPT.findall(html) == [stamp]
    assert landed_bundle.closure("main.js") == ["main.js"]


def test_shell_cache_follows_the_bundle_landing(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    before = client.get("/")
    assert f"/static/main.js?v={_FLEET}" in before.text

    monkeypatch.setattr(_helpers.JS_BUNDLE, "bundle", JsBundle(
        {"main.js": (b"x", "text/javascript")}, {"main.js": "main.js"}, {"main.js": []}))
    after = client.get("/", headers={"If-None-Match": before.headers["etag"]})

    assert after.status_code == 200
    assert f"/static/js-bundle/main.js?v={_FLEET}" in after.text
    assert after.headers["etag"] != before.headers["etag"]


def test_bundle_file_is_served_with_the_immutable_header(client: TestClient, landed_bundle: JsBundle) -> None:
    resp = client.get("/static/js-bundle/main.js")

    assert resp.status_code == 200
    assert resp.content == b"console.log('bundled');"
    assert resp.headers["content-type"].startswith("text/javascript")
    assert resp.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/static/js-bundle/main.js.map").headers["content-type"] == "application/json"


def test_bundle_route_is_a_404_before_the_build_lands_and_for_unknown_names(client: TestClient) -> None:
    assert client.get("/static/js-bundle/main.js").status_code == 404


def test_unknown_bundle_name_is_a_404_when_built(client: TestClient, landed_bundle: JsBundle) -> None:
    assert client.get("/static/js-bundle/chunk-nope.js").status_code == 404

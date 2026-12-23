"""The RISCO WebUI login redirect is the one server-supplied URL the client follows; it must stay on the WebUI origin."""

from __future__ import annotations

import asyncio

import pytest

from src.security import risco_webui as webui
from src.security.risco_client import RiscoCommandError


class _Response:
    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def text(self, **_: object) -> str:
        return ""


class _Session:
    """Answers the credential POST with a redirect to ``location`` and records every URL it is asked for."""

    def __init__(self, location: str) -> None:
        self.location = location
        self.fetched: list[str] = []

    def get(self, url: str, **_: object) -> _Response:
        self.fetched.append(url)
        return _Response(200)

    def post(self, url: str, **_: object) -> _Response:
        return _Response(302, {"Location": self.location})


@pytest.mark.parametrize(
    "location",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8447/api/units",
        "https://evil.example/SiteLogin/Index",
        "http://webui.riscocloud.com/SiteLogin/Index",
    ],
)
def test_login_redirect_off_the_webui_origin_is_refused(location: str) -> None:
    session = _Session(location)
    with pytest.raises(RiscoCommandError, match="another host"):
        asyncio.run(webui._webui_login(session, "user", "pw", "1234"))
    assert session.fetched == [webui._WEBUI_ROOT]  # only the login page itself; the redirect target is never fetched


def test_login_redirect_on_the_webui_origin_is_followed() -> None:
    assert webui._same_origin_url(webui._WEBUI_ROOT, "/SiteLogin/Index") == "https://webui.riscocloud.com/SiteLogin/Index"
    assert webui._same_origin_url(webui._WEBUI_ROOT, "https://webui.riscocloud.com/x") == "https://webui.riscocloud.com/x"

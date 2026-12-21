"""Classify pyicloud failures and word them for a person.

pyicloud nests Apple's response inside its own exceptions, so ``str(exc)`` can
be a Python tuple with a raw JSON body in it. The logs keep that text; the
Accounts sheet, the API and the Telegram alert get a sentence from
:func:`sign_in_error_detail` instead.

Every pyicloud import is lazy: tests substitute a fake service and must not
need the package at import time.
"""

from __future__ import annotations

import re
from typing import Iterator, Optional

# A real tag, comment or doctype opener — not a bare "<" in prose ("a < b").
_MARKUP_START = re.compile(r"<\s*[A-Za-z!/?]")
# What may dangle between Apple's message and the body it was glued to.
_DETAIL_JOINERS = " \t\r\n:;-—"
_SERVICE_ERROR_CODE = re.compile(r'"code"\s*:\s*"?(-?\d+)')
# A Python tuple/exception repr or a JSON body: nothing a person should read.
_MACHINE_TEXT = re.compile(r"Exception\(|serviceErrors|[{}]|^\(")

NEUTRAL_DETAIL = "Apple did not accept the sign-in; try again in a few minutes."


def is_auth_failure(exc: BaseException) -> bool:
    """Whether a fetch exception means the session itself needs re-auth."""

    try:
        from pyicloud.exceptions import (
            PyiCloud2FARequiredException,
            PyiCloud2SARequiredException,
            PyiCloudAuthRequiredException,
            PyiCloudFailedLoginException,
        )
    except ImportError:  # pragma: no cover - covered by requirements
        return False
    return isinstance(
        exc,
        (
            PyiCloud2FARequiredException,
            PyiCloud2SARequiredException,
            PyiCloudAuthRequiredException,
            PyiCloudFailedLoginException,
        ),
    )


def is_terms_failure(exc: BaseException) -> bool:
    """Whether Apple refused the sign-in until updated terms are accepted."""

    try:
        from pyicloud.exceptions import PyiCloudAcceptTermsException
    except ImportError:  # pragma: no cover - covered by requirements
        return False
    return isinstance(exc, PyiCloudAcceptTermsException)


def is_spent_challenge(exc: BaseException) -> bool:
    """Whether the 2FA challenge is used up, so only a new code can work."""

    try:
        from pyicloud.exceptions import PyiCloudTrustedDeviceChallengeRequiredException
    except ImportError:  # pragma: no cover - covered by requirements
        return False
    return isinstance(exc, PyiCloudTrustedDeviceChallengeRequiredException)


def readable_detail(text: str) -> str:
    """The human-readable part of an exception text, markup dropped.

    pyicloud appends Apple's raw response body to its message
    (``"<reason> (<code>): <body>"``), and for a 409 that body is a whole HTML
    page of script/template markup. The message always comes first, so keep
    what precedes the first tag; plain text passes through whole. Nothing
    readable left → ``""``, and callers show the status reason alone.
    """

    match = _MARKUP_START.search(text)
    if match:
        text = text[: match.start()]
    return text.strip(_DETAIL_JOINERS)


def sign_in_error_detail(exc: BaseException) -> str:
    """One plain sentence on why Apple refused, never a Python or JSON dump."""

    from pyicloud.exceptions import (
        PyiCloudAccountLockedException,
        PyiCloudConnectionException,
    )

    chain = list(_exception_chain(exc))
    if any(isinstance(item, PyiCloudAccountLockedException) for item in chain):
        return (
            "Apple has locked this account for security. The account holder must "
            "unlock it at iforgot.apple.com first."
        )
    if any(isinstance(item, PyiCloudConnectionException) for item in chain):
        return "Could not reach Apple. Check the internet connection and try again."

    status = _http_status(chain)
    if status is not None and 500 <= status < 600:
        return (
            f"Apple's sign-in service is unavailable right now (HTTP {status}). "
            "Try again in 15 minutes."
        )
    text = str(exc)
    if "initiate srp authentication" in text:
        code = _SERVICE_ERROR_CODE.search(text)
        suffix = f" (error {code.group(1)})" if code else ""
        return (
            f"Apple refused to start the sign-in{suffix}. Wait 15 minutes before "
            "trying again; repeated attempts can make Apple refuse for longer."
        )
    if "Invalid email/password" in text:
        return (
            "Apple rejected the sign-in. If it keeps happening, check that the "
            "account's saved password is still right."
        )
    readable = readable_detail(text)
    if not readable or _MACHINE_TEXT.search(readable):
        return NEUTRAL_DETAIL
    return readable


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and everything it wraps, by cause or as a constructor argument."""

    pending, seen = [exc], set()
    while pending:
        item = pending.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        if item.__cause__ is not None:
            pending.append(item.__cause__)
        pending.extend(arg for arg in item.args if isinstance(arg, BaseException))


def _http_status(chain: list[BaseException]) -> Optional[int]:
    """The first HTTP status an exception in the chain carries."""

    for item in chain:
        response = getattr(item, "response", None)
        for value in (getattr(response, "status_code", None), getattr(item, "code", None)):
            if isinstance(value, int) and 100 <= value < 600:
                return value
    return None

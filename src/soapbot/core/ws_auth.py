"""Shared authentication for every host-owned WebSocket server.

Why one module instead of three inline copies
---------------------------------------------
The gateway, the reverse OneBot listener and the protocol end each used to parse the
header, the query string and compare the token themselves. A check written twice is a
check that can drift: the WebSocket route that "re-implemented auth" is exactly how
PYSEC-2026-3642 lost the database-only half of its checks. Everything both servers need
lives here, and both call it — including the handshake-time rejection.

What these tokens are, and what they are not
--------------------------------------------
All three servers authenticate a *service* token (bot ↔ protocol end / OneBot peer),
configured by the operator, not a user session. There is therefore no ``exp`` claim to
re-check during the connection and no role row to reload: the token is valid until the
operator changes it, and changing it takes a restart. User-token authentication lives in
``api/auth.py`` and is used by HTTP and SSE only; this module must not be mistaken for it.

Rules
-----
* A token is accepted from ``Authorization: Bearer``. The query string is read only when
  the operator opts in per server (``allow_query_token``), because the full URL lands in
  proxy logs, CDN caches, browser history and shell history. OneBot clients that cannot
  set a header are the reason the opt-in exists, not the default.
* Comparison is constant time (``hmac.compare_digest``) and an empty configured token
  never authorises anything; callers refuse to start without one (except the explicitly
  opted-in unauthenticated reverse listener, which marks its events unauthenticated).
* ``reject_handshake`` runs inside websockets' ``process_request`` hook: an
  unauthenticated peer is refused during the HTTP upgrade, not after a ``101`` followed
  by a close frame. Handler-side checks stay as defence in depth.
"""

from __future__ import annotations

import hmac
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs

QUERY_PARAMETER = "access_token"

MISSING = "missing_token"
INVALID = "invalid_token"
QUERY_FORBIDDEN = "query_token_forbidden"


def bearer_token(headers: Any) -> str:
    """The ``Authorization: Bearer`` value, or ``""``. Header parsing, not a regex.

    A **duplicated** header is refused rather than resolved: websockets' ``Headers.get``
    raises ``MultipleValuesError`` when the key appears twice, and any mapping error is
    mapped to "no token". The Codecov bug is precisely two transports disagreeing about
    which duplicate wins; refusing is the only rule that cannot drift between them.
    """
    try:
        header = headers.get("Authorization", "") if headers is not None else ""
    except Exception:
        return ""
    header = str(header or "").strip()
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


def query_token(path: str) -> str:
    """The query-string token, or ``""``. Only call this where it is allowed."""
    raw = str(path or "")
    if "?" not in raw:
        return ""
    try:
        values = parse_qs(raw.split("?", 1)[1])
    except ValueError:
        return ""
    return str((values.get(QUERY_PARAMETER) or [""])[0] or "")


def presented_token(
    headers: Any, path: str, *, allow_query: bool = False
) -> tuple[str, str]:
    """``(token, reason)``; reason is empty when a token was presented.

    A query token is not merely ignored when ``allow_query`` is false — it is reported
    as ``query_token_forbidden`` so the rejection is explicit and auditable rather than
    looking like "no token".
    """
    token = bearer_token(headers)
    if token:
        return token, ""
    from_query = query_token(path)
    if from_query:
        return ("", QUERY_FORBIDDEN) if not allow_query else (from_query, "")
    return "", MISSING


def token_matches(presented: Any, expected: Any) -> bool:
    """Constant-time comparison; an empty expected token authorises nothing."""
    if not presented or not expected:
        return False
    # Compared as UTF-8 bytes: ``hmac.compare_digest`` refuses str values that are not
    # ASCII-only (raises TypeError), so a non-ASCII credential crashed the check
    # instead of simply mismatching.
    return hmac.compare_digest(
        str(presented).encode("utf-8"), str(expected).encode("utf-8")
    )


def request_authorized(
    headers: Any, path: str, expected: str, *, allow_query: bool = False
) -> tuple[bool, str]:
    """Handler-side re-check: ``(allowed, reason)``."""
    token, reason = presented_token(headers, path, allow_query=allow_query)
    if reason:
        return False, reason
    if not token_matches(token, expected):
        return False, INVALID
    return True, ""


def reject_handshake(
    connection: Any,
    request: Any,
    expected: str,
    *,
    allow_query: bool = False,
) -> Any | None:
    """``process_request`` hook: return a 401 response, or ``None`` to upgrade.

    websockets calls this before sending ``101``; returning a response refuses the
    upgrade, so the peer never reaches the message loop.
    """
    token, reason = presented_token(
        getattr(request, "headers", None),
        str(getattr(request, "path", "") or ""),
        allow_query=allow_query,
    )
    if not reason and token_matches(token, expected):
        return None
    return connection.respond(HTTPStatus.UNAUTHORIZED, f"{reason or INVALID}\n")

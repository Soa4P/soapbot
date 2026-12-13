"""``soapbot.core.ws_auth``: one shared WebSocket authentication helper for every
host-owned WS server.

The point of this module is that the header/query/token logic exists once: three servers
used to inline it, and a check written three times is a check that drifts. These tests
pin the rules that must not drift:

* the header is the only default channel — a query token is refused unless the server
  opted in (URLs land in proxy logs, CDN caches and history);
* comparison is constant time and an empty configured token authorises nothing;
* the handshake hook refuses the upgrade itself, not a 101 followed by a close.
"""

from __future__ import annotations

from http import HTTPStatus

import pytest

from soapbot.core import ws_auth


class _Headers(dict):
    """Case-insensitive enough for the one key the helper reads."""


class _Request:
    def __init__(self, *, headers: dict | None = None, path: str = "/") -> None:
        self.headers = headers or {}
        self.path = path


class _Connection:
    def __init__(self) -> None:
        self.responses: list[tuple[int, str]] = []

    def respond(self, status, text: str = ""):
        self.responses.append((int(status), text))
        return f"{int(status)} {text}"


def test_a_bearer_header_is_the_default_channel() -> None:
    headers = {"Authorization": "Bearer s3cret"}

    assert ws_auth.bearer_token(headers) == "s3cret"
    assert ws_auth.bearer_token({"Authorization": "bearer lower"}) == "lower"
    assert ws_auth.presented_token(headers, "/ws") == ("s3cret", "")


def test_a_query_token_is_refused_unless_the_server_opted_in() -> None:
    assert ws_auth.presented_token({}, "/ws?access_token=s3cret") == (
        "",
        ws_auth.QUERY_FORBIDDEN,
    )
    assert ws_auth.presented_token({}, "/ws?access_token=s3cret", allow_query=True) == (
        "s3cret",
        "",
    )


def test_a_missing_token_is_reported_as_missing_not_invalid() -> None:
    assert ws_auth.presented_token({}, "/ws") == ("", ws_auth.MISSING)


def test_an_empty_expected_token_never_authorises() -> None:
    assert ws_auth.token_matches("", "") is False
    assert ws_auth.token_matches("s3cret", "") is False
    assert ws_auth.token_matches("s3cret", "s3cret") is True


def test_handler_side_check_returns_the_reason() -> None:
    assert ws_auth.request_authorized(
        {"Authorization": "Bearer s3cret"}, "/ws", "s3cret"
    ) == (True, "")
    assert ws_auth.request_authorized({}, "/ws?access_token=s3cret", "s3cret") == (
        False,
        ws_auth.QUERY_FORBIDDEN,
    )
    assert ws_auth.request_authorized(
        {"Authorization": "Bearer nope"}, "/ws", "s3cret"
    ) == (False, ws_auth.INVALID)


def test_the_handshake_hook_refuses_before_the_upgrade() -> None:
    connection = _Connection()

    assert ws_auth.reject_handshake(
        connection, _Request(headers={"Authorization": "Bearer s3cret"}), "s3cret"
    ) is None
    assert connection.responses == []

    refused = ws_auth.reject_handshake(connection, _Request(), "s3cret")
    assert refused.startswith(str(HTTPStatus.UNAUTHORIZED))
    assert connection.responses[-1][0] == HTTPStatus.UNAUTHORIZED
    assert ws_auth.MISSING in connection.responses[-1][1]


def test_the_handshake_hook_rejects_a_query_token_without_opt_in() -> None:
    connection = _Connection()

    ws_auth.reject_handshake(
        connection, _Request(path="/ws?access_token=s3cret"), "s3cret"
    )

    assert connection.responses[-1][0] == HTTPStatus.UNAUTHORIZED
    assert ws_auth.QUERY_FORBIDDEN in connection.responses[-1][1]


def test_the_handshake_hook_accepts_a_query_token_when_opted_in() -> None:
    connection = _Connection()

    result = ws_auth.reject_handshake(
        connection,
        _Request(path="/ws?access_token=s3cret"),
        "s3cret",
        allow_query=True,
    )

    assert result is None
    assert connection.responses == []


def test_a_raising_header_mapping_is_treated_as_no_token() -> None:
    class _Broken:
        def get(self, *args):
            raise RuntimeError("boom")

    assert ws_auth.bearer_token(_Broken()) == ""


def test_the_query_parser_survives_a_garbage_query() -> None:
    assert ws_auth.query_token("/ws?%zz") == ""
    assert ws_auth.query_token("") == ""


@pytest.mark.parametrize("path", ["/ws?access_token=", "/ws?other=1"])
def test_an_empty_or_unrelated_query_token_is_missing(path: str) -> None:
    assert ws_auth.presented_token({}, path) == ("", ws_auth.MISSING)

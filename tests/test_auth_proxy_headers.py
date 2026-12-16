"""A relayed request is not a local request, even when the socket is local.

Follow-up to S-AUTH-10. uvicorn trusts ``X-Forwarded-For`` from 127.0.0.1 by default
and rewrites the client address from it. A same-host reverse proxy that does not set
that header leaves the client address at 127.0.0.1 for every public request. Before
this fix, the credential-less loopback branch was then guarded by the Host check alone,
and a proxied domain passes that check by design.

The rule: any forwarding header on a credential-less request means a relay sits in
between, so the loopback branch is not taken and the caller must authenticate.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from soapbot.api.auth import is_loopback
from soapbot.app import create_app
from soapbot.config import settings

PROBE = "/api/memory/items"
LOCAL_HOST = "127.0.0.1:6185"

FORWARDING = (
    ("X-Forwarded-For", "203.0.113.9"),
    ("Forwarded", "for=203.0.113.9;proto=https"),
    ("X-Real-IP", "203.0.113.9"),
    ("X-Forwarded-Host", "panel.example.com"),
    ("X-Forwarded-Proto", "https"),
)


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "trusted_hosts", ["panel.example.com"])
    app = create_app()
    with TestClient(app) as c:
        yield c


@pytest.mark.parametrize(("name", "value"), FORWARDING)
def test_a_relayed_credential_less_request_must_authenticate(
    client: TestClient, name: str, value: str
) -> None:
    response = client.get(PROBE, headers={"host": "panel.example.com", name: value})

    assert response.status_code == 401, (name, response.status_code)
    assert response.headers.get("www-authenticate", "").lower().startswith("bearer")


def test_header_names_are_matched_case_insensitively(client: TestClient) -> None:
    response = client.get(PROBE, headers={"host": LOCAL_HOST, "x-FORWARDED-for": "10.0.0.1"})

    assert response.status_code == 401


def test_an_unrelayed_local_request_keeps_the_loopback_path(client: TestClient) -> None:
    """The fix must not take away the local read path it is protecting."""
    response = client.get(PROBE, headers={"host": LOCAL_HOST})

    assert response.status_code not in (401, 403), response.status_code


def test_a_credentialed_relayed_request_is_unaffected(client: TestClient) -> None:
    """Behind a proxy the panel logs in; the token settles identity, not the socket."""
    init_token = (settings.data_dir / "init_token.txt").read_text(encoding="utf-8").strip()
    login = client.post(
        "/api/auth/login", json={"init_token": init_token}, headers={"host": LOCAL_HOST}
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]

    response = client.get(
        PROBE,
        headers={
            "host": "panel.example.com",
            "X-Forwarded-For": "203.0.113.9",
            "Authorization": f"Bearer {token}",
        },
    )

    assert response.status_code not in (401, 403), response.status_code


def test_is_loopback_refuses_a_local_peer_that_is_relaying() -> None:
    relayed = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "203.0.113.9"},
    )
    direct = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})

    assert is_loopback(relayed) is False
    assert is_loopback(direct) is True


def test_a_stand_in_without_headers_is_still_judged_by_address() -> None:
    """Existing unit tests build minimal request objects; they must keep working."""
    local = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    remote = SimpleNamespace(client=SimpleNamespace(host="198.51.100.7"))

    assert is_loopback(local) is True
    assert is_loopback(remote) is False


def test_an_empty_forwarding_header_does_not_count() -> None:
    """A blank value carries no claim about another party."""
    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"), headers={"x-forwarded-for": ""}
    )

    assert is_loopback(request) is True

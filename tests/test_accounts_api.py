"""The account endpoints, exercised over HTTP rather than through the service layer.

``tests/test_accounts.py`` proves the rules (one owner, hashed invites, membership is the
only grant). This file proves the *routes* obey them: a status code and a body are what
an operator meets, and the dependency stack — role floors, the credential requirement,
the cross-site check — lives only at this level. Testing the service directly would pass
even if the route were mounted without ``require_role``.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from soapbot.accounts import create_invite, create_owner, redeem_invite
from soapbot.api.accounts import router as accounts_router
from soapbot.api.auth import require_api_auth
from soapbot.memory.db import AccountRow, Database


@pytest.fixture
async def env(tmp_path, monkeypatch):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'accounts-api.db'}")
    await database.init()
    memory = SimpleNamespace(db=database)
    runtime = SimpleNamespace(memory=memory)
    monkeypatch.setattr("soapbot.app.get_runtime", lambda: runtime)

    owner = await create_owner(database, username="alice", password="correct horse battery")
    code = await create_invite(database, created_by=owner.id, session_keys=("qq:group:1",))
    member = await redeem_invite(
        database, code=code, username="bob", password="correct horse battery"
    )

    app = FastAPI()
    app.include_router(accounts_router)
    current = {"subject": str(owner.id), "role": owner.role, "mode": "token"}

    async def fake_auth() -> dict[str, str]:
        # ``mode`` is what ``require_credential`` inspects: a token-backed call may
        # change state, a loopback read may not.
        return dict(current)

    app.dependency_overrides[require_api_auth] = fake_auth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            current=current,
            owner=owner,
            member=member,
            database=database,
        )
    await database.close()


async def test_creating_a_second_owner_is_a_409_with_the_authored_reason(env) -> None:
    response = await env.client.post(
        "/api/accounts/owner", json={"username": "bob", "password": "another long password"}
    )
    assert response.status_code == 409
    # The body is the service's own sentence, not a traceback or a generic "conflict".
    assert "已有账号" in response.json()["detail"]


async def test_registering_with_an_unknown_invite_is_a_400(env) -> None:
    response = await env.client.post(
        "/api/accounts/register",
        json={
            "invite": "not-a-real-invite-code",
            "username": "carol",
            "password": "correct horse battery",
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "邀请码无效"


async def test_register_is_rate_limited_per_client(env) -> None:
    """S-AUTH-03: unauthenticated junk-invite traffic is bounded.

    The hash moved behind the invite check and off the event loop, and this budget
    stops the loop from being offered at all after the first handful.
    """
    body = {
        "invite": "still-not-a-real-code",
        "username": "dave",
        "password": "correct horse battery",
    }
    statuses = [(await env.client.post("/api/accounts/register", json=body)).status_code
                for _ in range(6)]
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429, statuses


async def test_five_wrong_passwords_do_not_lock_a_different_account(env) -> None:
    """S-AUTH-13: the guessing budget is per account, not per office NAT address.

    The old limiter was keyed only by client address and shared with bootstrap login,
    so five wrong passwords from one shared IP locked every colleague out for five
    minutes. Same address, different username must stay usable.
    """
    for _ in range(5):
        response = await env.client.post(
            "/api/accounts/login",
            json={"username": "alice", "password": "definitely wrong password"},
        )
        assert response.status_code == 401
    blocked = await env.client.post(
        "/api/accounts/login",
        json={"username": "alice", "password": "definitely wrong password"},
    )
    assert blocked.status_code == 429

    colleague = await env.client.post(
        "/api/accounts/login",
        json={"username": "bob", "password": "correct horse battery"},
    )
    # The fixture has no token service, so a *successful* credential check ends in 503
    # at the issue step. What matters here is that the limiter did not refuse it: a 429
    # would mean one account's failures locked the colleague out.
    assert colleague.status_code != 429, "同一出口 IP 的另一个账号不应被连坐"


async def test_username_spraying_from_one_address_is_capped(env) -> None:
    """The per-address cap bounds a script trying a new username every attempt.

    Keying only by (address, username) would give every invented name a fresh budget,
    which is an unbounded password-spraying surface; the coarse cap closes that while
    still leaving the per-account budget in charge of guessing one account.
    """
    statuses = []
    for index in range(21):
        response = await env.client.post(
            "/api/accounts/login",
            json={"username": f"ghost{index}", "password": "definitely wrong password"},
        )
        statuses.append(response.status_code)
    assert statuses[:20] == [401] * 20
    assert statuses[20] == 429


async def test_one_account_is_capped_across_many_addresses(env) -> None:
    """Credential stuffing changes address; the account budget has to follow the name.

    Both limiters above key on the client address, so a botnet gets one free guess per
    machine per window — the shape of stuffing, not of one machine guessing. The
    account-name budget is what bounds the total, and the price (a targeted account can
    be made to wait) is why the threshold is 10 in 10 minutes rather than 3 in 5.
    """
    wrong = {"username": "alice", "password": "definitely wrong password"}
    statuses = []
    for index in range(10):
        transport = httpx.ASGITransport(
            app=env.app, client=(f"10.9.0.{index + 1}", 40000)
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/api/accounts/login", json=wrong)
            statuses.append(response.status_code)
    # Every address is well under its own budget; only the name budget can refuse.
    assert statuses == [401] * 10

    transport = httpx.ASGITransport(app=env.app, client=("10.9.0.99", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        blocked = await client.post("/api/accounts/login", json=wrong)
        assert blocked.status_code == 429

        # The budget is per account name, not a global lockout: another name from a
        # fresh address is still evaluated (503 at issue time, no token service here).
        colleague = await client.post(
            "/api/accounts/login",
            json={"username": "bob", "password": "correct horse battery"},
        )
        assert colleague.status_code != 429


async def test_a_member_cannot_list_accounts(env) -> None:
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    response = await env.client.get("/api/accounts")
    assert response.status_code == 403


async def test_a_member_cannot_mint_an_invite(env) -> None:
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    response = await env.client.post("/api/accounts/invites", json={"role": "member"})
    assert response.status_code == 403


async def test_a_caller_without_a_credential_cannot_mint_an_invite(env) -> None:
    """Loopback reads are allowed; minting a code that grants archive access is not."""
    env.current.pop("mode")
    response = await env.client.post("/api/accounts/invites", json={"role": "member"})
    assert response.status_code == 401


async def test_me_reports_the_account_and_only_its_granted_sessions(env) -> None:
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    body = (await env.client.get("/api/accounts/me")).json()
    assert body["username"] == "bob"
    assert body["role"] == "member"
    assert body["sessions"] == ["qq:group:1"]


async def test_me_refuses_a_token_whose_account_was_removed(env) -> None:
    env.current["subject"] = "9999"
    response = await env.client.get("/api/accounts/me")
    assert response.status_code == 401


async def test_disabling_an_account_ends_the_session_it_already_started(env) -> None:
    """``authenticate`` refusing a disabled account only blocks the *next* login.

    The cookie issued before the flip keeps working until it expires, so without this
    check "disable" would mean "no new logins" while the incumbent reads on.
    """
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    assert (await env.client.get("/api/accounts/me")).status_code == 200

    async with env.database.write() as session:
        await session.execute(
            AccountRow.__table__.update()
            .where(AccountRow.id == env.member.id)
            .values(status="disabled")
        )

    assert (await env.client.get("/api/accounts/me")).status_code == 401


# ============================================================ the documented setup flow

def test_the_documented_curl_bootstrap_flow_actually_works(tmp_path, monkeypatch) -> None:
    """``docs/public-user-guide.md`` tells the operator to curl ``/api/accounts/owner``.

    That example is a claim about the whole dependency stack: the bootstrap token must
    authenticate, satisfy the ADMIN floor, pass ``require_credential``, find a live
    database behind the runtime, and leave an account behind — none of which the
    router-level tests above exercise, because they override ``require_api_auth`` and
    hand the routes a bare ``FastAPI()``. A doc example that 503s or 401s is worse than
    no example, so this one is copy-pasted from the doc verbatim.
    """
    from fastapi.testclient import TestClient

    from soapbot.app import create_app
    from soapbot.config import settings as live_settings

    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "providers.yaml").write_text("providers: []\n", encoding="utf-8")
    (config_dir / "adapters.yaml").write_text("adapters: []\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(live_settings, "enable_runtime", True)
    monkeypatch.setattr(live_settings, "config_dir", config_dir)
    monkeypatch.setattr(live_settings, "data_dir", data_dir)
    monkeypatch.setattr(live_settings, "init_token", SecretStr("bootstrap-doc"))

    with TestClient(create_app()) as client:
        login = client.post("/api/auth/login", json={"init_token": "bootstrap-doc"})
        assert login.status_code == 200
        operator = {"Authorization": f"Bearer {login.json()['access_token']}"}

        # The bootstrap credential can create the first account...
        created = client.post(
            "/api/accounts/owner",
            json={"username": "owner", "password": "correct horse battery"},
            headers=operator,
        )
        assert created.status_code == 200, created.text

        # ...and cannot do it twice, so the endpoint is not a public signup.
        again = client.post(
            "/api/accounts/owner",
            json={"username": "intruder", "password": "correct horse battery"},
            headers=operator,
        )
        assert again.status_code == 409

        # The account signs in through its own route and reads the archive with its own
        # token; the bootstrap token is not an archive key.
        signed = client.post(
            "/api/accounts/login", json={"username": "owner", "password": "correct horse battery"}
        )
        assert signed.status_code == 200
        account_header = {"Authorization": f"Bearer {signed.json()['access_token']}"}
        assert client.get("/api/chat/sessions", headers=account_header).status_code == 200
        assert client.get("/api/chat/sessions", headers=operator).status_code == 401


async def test_an_owner_can_disable_a_member_and_the_old_cookie_stops_working(env) -> None:
    """Disabling has to end the session it already started, not just the next login."""
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    assert (await env.client.get("/api/accounts/me")).status_code == 200

    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    disabled = await env.client.post(
        f"/api/accounts/{env.member.id}/status", json={"status": "disabled"}
    )
    assert disabled.status_code == 200
    assert disabled.json()["account"]["status"] == "disabled"

    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    assert (await env.client.get("/api/accounts/me")).status_code == 401


async def test_disabling_cuts_off_the_tokens_the_account_already_holds(env, tmp_path) -> None:
    """The route must revoke the subject, not only flip the row.

    ``/api/accounts/me`` re-reads the row, so it would 401 on its own; a role-only
    endpoint (diagnostics/metrics) has no such check and would keep answering the token
    until expiry. The store is the thing that makes "disable" immediate everywhere.
    """
    from soapbot.api.auth import _STATE_KEY, AuthState
    from soapbot.security.revocation import RevocationStore

    store = RevocationStore(tmp_path / "revocations.json")
    setattr(env.app.state, _STATE_KEY, AuthState(revocations=store))

    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    response = await env.client.post(
        f"/api/accounts/{env.member.id}/status", json={"status": "disabled"}
    )
    assert response.status_code == 200

    subject = str(env.member.id)
    now = int(time.time())
    assert store.is_revoked("", issued_at=now - 1, subject=subject) is True
    assert store.is_revoked("", issued_at=now + 60, subject=subject) is False, (
        "a token minted after a later re-login must still work"
    )


async def test_re_enabling_does_not_clear_the_cut_off(env, tmp_path) -> None:
    """Re-enabling restores the account, not the sessions that existed at disable time."""
    from soapbot.api.auth import _STATE_KEY, AuthState
    from soapbot.security.revocation import RevocationStore

    store = RevocationStore(tmp_path / "revocations.json")
    setattr(env.app.state, _STATE_KEY, AuthState(revocations=store))
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})

    await env.client.post(
        f"/api/accounts/{env.member.id}/status", json={"status": "disabled"}
    )
    await env.client.post(f"/api/accounts/{env.member.id}/status", json={"status": "active"})

    assert store.snapshot()["subjects"], "the cut-off must survive the re-enable"


async def test_a_disabled_account_can_be_enabled_again(env) -> None:
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    await env.client.post(f"/api/accounts/{env.member.id}/status", json={"status": "disabled"})

    back = await env.client.post(
        f"/api/accounts/{env.member.id}/status", json={"status": "active"}
    )
    assert back.status_code == 200
    assert back.json()["account"]["status"] == "active"


async def test_a_member_cannot_disable_anybody(env) -> None:
    env.current.update({"subject": str(env.member.id), "role": env.member.role})
    response = await env.client.post(
        f"/api/accounts/{env.owner.id}/status", json={"status": "disabled"}
    )
    assert response.status_code == 403


def _as_member(env) -> None:
    """Act as the member, whatever the token currently claims."""
    env.current.update({"subject": str(env.member.id), "role": env.member.role})


async def test_a_member_cannot_bind_a_qq_number_to_any_account(env) -> None:
    """The id in the path is not an authorisation: a member cannot reach it at all.

    Cross-account access is an operator power in this single-tenant deployment; the
    member's own identity always comes from the token subject, never from a path or
    body id.
    """
    _as_member(env)
    response = await env.client.put(
        f"/api/accounts/{env.member.id}/binding", json={"qq_user_id": "100012345"}
    )
    assert response.status_code == 403


async def test_a_member_cannot_grant_membership_to_anyone(env) -> None:
    _as_member(env)
    response = await env.client.post(
        "/api/accounts/memberships",
        json={"account_id": env.member.id, "session_key": "onebot11:group:999"},
    )
    assert response.status_code == 403


async def test_the_last_active_owner_cannot_be_disabled(env) -> None:
    """Otherwise nobody could switch it back on without editing the database."""
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    response = await env.client.post(
        f"/api/accounts/{env.owner.id}/status", json={"status": "disabled"}
    )
    assert response.status_code == 400
    assert "owner" in response.json()["detail"]


# ------------------------------------------------------- audit trail (S-AUTH-09)


def _events(action: str) -> list[dict]:
    from soapbot.security.audit import get_audit_log

    return [e for e in get_audit_log().recent(limit=500) if e["action"] == action]


async def test_a_refused_login_is_recorded(env) -> None:
    """A stream of these is what credential stuffing looks like from the server side.

    It used to be a ``logger`` line only: rotated, unstructured, and invisible to the
    panel's security page — the place an operator actually looks.
    """
    response = await env.client.post(
        "/api/accounts/login", json={"username": "bob", "password": "wrong password"}
    )
    assert response.status_code == 401

    events = _events("account_login")
    assert events and events[-1]["outcome"] == "deny"
    # The row must not reintroduce the enumeration oracle the response body avoids:
    # no username, and of course no password.
    assert "bob" not in events[-1]["detail"]
    assert "wrong" not in events[-1]["detail"]


async def test_a_status_change_is_recorded_with_who_did_it(env) -> None:
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    await env.client.post(
        f"/api/accounts/{env.member.id}/status", json={"status": "disabled"}
    )

    events = _events("account_status")
    assert events and events[-1]["outcome"] == "allow"
    assert f"target={env.member.id}" in events[-1]["detail"]
    assert f"actor={env.owner.id}" in events[-1]["detail"]


async def test_an_invite_is_recorded_without_the_code(env) -> None:
    """The invitation is a working credential; the audit row must not carry it."""
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    response = await env.client.post("/api/accounts/invites", json={"role": "member"})
    assert response.status_code == 200
    code = response.json()["invite"]

    events = _events("invite_create")
    assert events and events[-1]["outcome"] == "allow"
    assert code not in events[-1]["detail"]
    assert "role=member" in events[-1]["detail"]


async def test_a_qq_binding_is_recorded(env) -> None:
    env.current.update({"subject": str(env.owner.id), "role": env.owner.role})
    response = await env.client.put(
        f"/api/accounts/{env.member.id}/binding", json={"qq_user_id": "100012345"}
    )
    assert response.status_code == 200

    events = _events("qq_bind")
    assert events and events[-1]["outcome"] == "allow"
    assert "qq=100012345" in events[-1]["detail"]


async def test_an_unknown_field_is_rejected_not_ignored(env) -> None:
    """`extra='ignore'` is pydantic's default, not a decision.

    A body carrying ``role`` has no effect today — the handler reads only the model's
    fields — but "silently dropped" and "accepted" must not look the same to a client,
    and a future handler that reads ``payload.__dict__`` would inherit the surprise.
    """
    response = await env.client.post(
        "/api/accounts/login",
        json={
            "username": "alice",
            "password": "correct horse battery",
            "role": "owner",
        },
    )

    assert response.status_code == 422


def test_the_bootstrap_login_model_rejects_unknown_fields() -> None:
    from pydantic import ValidationError

    from soapbot.api.auth import LoginRequest

    with pytest.raises(ValidationError):
        LoginRequest.model_validate({"init_token": "one-time", "role": "owner"})

"""Chat archive endpoints: isolation, cursor semantics, notes that go nowhere.

The isolation test is the point of the file. A member account must receive an empty
session list and a 404 for someone else's session, decided by the server — a UI that
hides a row is not a boundary.

Notes are tested for two things at once: the row lands with ``role="note"`` and
``adapter="web"``, and the response says ``delivered: False``. There is no adapter in
the fake runtime at all, so a call to ``send`` would raise instead of silently working.
"""

from __future__ import annotations

import json as _json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from soapbot.accounts import create_invite, create_owner, redeem_invite
from soapbot.api.auth import require_api_auth
from soapbot.api.chat import event_stream
from soapbot.api.chat import router as chat_router
from soapbot.memory.db import Database
from soapbot.memory.store import MemoryStore


@pytest.fixture
async def env(tmp_path, monkeypatch):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'chat.db'}")
    await database.init()
    memory = MemoryStore(database)
    runtime = SimpleNamespace(memory=memory)
    monkeypatch.setattr("soapbot.app.get_runtime", lambda: runtime)

    for session in ("qq:group:1", "qq:group:2"):
        await memory.archive_message(
            session_key=session, role="user", content=f"hello from {session}", adapter="onebot11"
        )
        await memory.archive_message(
            session_key=session, role="assistant", content="hi", adapter="onebot11"
        )

    owner = await create_owner(database, username="alice", password="correct horse battery")
    code = await create_invite(database, created_by=owner.id, session_keys=("qq:group:1",))
    member = await redeem_invite(
        database, code=code, username="bob", password="correct horse battery"
    )

    app = FastAPI()
    app.include_router(chat_router)
    current = {"account": owner}

    async def fake_auth() -> dict[str, str]:
        account = current["account"]
        # ``subject`` is overridable so one test can present the bootstrap token, whose
        # subject is the literal string "operator" rather than a numeric account id.
        return {
            "subject": current.get("subject") or str(account.id),
            "role": current.get("role") or account.role,
        }

    app.dependency_overrides[require_api_auth] = fake_auth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            current=current,
            owner=owner,
            member=member,
            database=database,
            memory=memory,
        )
    await database.close()


async def test_owner_sees_every_session(env) -> None:
    response = await env.client.get("/api/chat/sessions")
    assert response.status_code == 200
    body = response.json()
    assert body["scope"] == "all"
    assert {row["session_key"] for row in body["sessions"]} == {"qq:group:1", "qq:group:2"}


async def test_member_sees_only_granted_sessions(env) -> None:
    env.current["account"] = env.member
    response = await env.client.get("/api/chat/sessions")
    assert response.status_code == 200
    body = response.json()
    assert body["scope"] == "member"
    assert [row["session_key"] for row in body["sessions"]] == ["qq:group:1"]


async def test_member_gets_404_for_an_ungranted_session(env) -> None:
    env.current["account"] = env.member
    response = await env.client.get("/api/chat/messages", params={"session_key": "qq:group:2"})
    assert response.status_code == 404
    # Not even the note endpoint, which is a write.
    response = await env.client.post(
        "/api/chat/notes", json={"session_key": "qq:group:2", "content": "peek"}
    )
    assert response.status_code == 404


async def test_messages_use_after_id_not_offset(env) -> None:
    first = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:1", "limit": 1}
    )
    assert first.status_code == 200
    page = first.json()
    assert len(page["messages"]) == 1
    cursor = page["next_after_id"]
    assert cursor == page["messages"][0]["id"]

    second = await env.client.get(
        "/api/chat/messages",
        params={"session_key": "qq:group:1", "after_id": cursor, "limit": 1},
    )
    assert second.json()["messages"][0]["id"] > cursor
    # No overlap between pages, which an offset would not guarantee under writes.
    assert second.json()["messages"][0]["id"] != cursor


async def test_a_note_is_archived_and_not_delivered(env) -> None:
    response = await env.client.post(
        "/api/chat/notes", json={"session_key": "qq:group:1", "content": "记住这个"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["delivered"] is False
    assert body["note"]["role"] == "note"
    assert body["note"]["adapter"] == "web"

    rows = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:1", "after_id": body["note"]["id"] - 1}
    )
    note = rows.json()["messages"][-1]
    assert note["content"] == "记住这个"
    assert note["role"] == "note"


async def test_empty_note_is_rejected(env) -> None:
    response = await env.client.post(
        "/api/chat/notes", json={"session_key": "qq:group:1", "content": "   "}
    )
    assert response.status_code == 400


async def test_stream_replays_the_backlog_from_the_cursor(env) -> None:
    """The generator is driven directly: an endless ASGI stream would hang teardown."""

    class _Connected:
        async def is_disconnected(self) -> bool:
            return False

    stream = event_stream(env.memory, _Connected(), "qq:group:1", 0)
    try:
        first = await stream.__anext__()
    finally:
        await stream.aclose()
    assert first.startswith("data: ")
    payload = _json.loads(first.removeprefix("data: "))
    assert payload["session_key"] == "qq:group:1"
    assert payload["role"] == "user"


async def test_stream_stops_when_revalidation_fails(env, monkeypatch) -> None:
    """A live stream must re-check auth/account/membership, not only at connect."""
    monkeypatch.setattr("soapbot.api.chat.STREAM_INTERVAL_SECONDS", 0)

    class _Connected:
        async def is_disconnected(self) -> bool:
            return False

    calls = {"n": 0}

    async def revalidate() -> bool:
        calls["n"] += 1
        return calls["n"] <= 1

    stream = event_stream(
        env.memory, _Connected(), "qq:group:1", 0, revalidate=revalidate
    )
    chunks: list[str] = []
    try:
        async for chunk in stream:
            chunks.append(chunk)
    finally:
        await stream.aclose()
    assert calls["n"] == 2
    assert any(chunk.startswith("data: ") for chunk in chunks)


async def test_recheck_stream_access_fails_closed_when_auth_is_revoked(monkeypatch) -> None:
    from fastapi import HTTPException

    from soapbot.api import chat as chat_module

    def denied(*_args, **_kwargs):
        raise HTTPException(status_code=401, detail="token revoked")

    monkeypatch.setattr(chat_module, "authenticate", denied)
    assert (
        await chat_module._recheck_stream_access(
            SimpleNamespace(headers={}), "qq:group:1"
        )
        is False
    )


async def test_stream_rejects_a_cross_site_origin(env) -> None:
    """SSE GET cannot use a CSRF token, so the Origin check lives on the stream path."""
    response = await env.client.get(
        "/api/chat/stream",
        params={"session_key": "qq:group:1"},
        headers={"origin": "https://evil.example"},
    )
    assert response.status_code == 403


async def test_every_surface_off_means_the_endpoint_disappears(env, monkeypatch) -> None:
    # Patched on the settings object, not the environment: ``.env`` is read by
    # pydantic-settings and never lands in ``os.environ``, so an env-only test would
    # pass while the real switch silently did nothing.
    monkeypatch.setattr(
        "soapbot.api.chat.settings",
        SimpleNamespace(
            chat_web_enabled=False,
            chat_app_enabled=False,
            chat_desktop_enabled=False,
            chat_talk_enabled=False,
        ),
    )
    response = await env.client.get("/api/chat/sessions")
    assert response.status_code == 404
    surfaces = await env.client.get("/api/chat/surfaces")
    assert surfaces.json() == {"web": False, "app": False, "desktop": False, "talk": False}


async def test_default_flags_leave_only_the_web_surface_on() -> None:
    """The shipped defaults, read from the real Settings class rather than a stub."""
    from soapbot.config import Settings

    defaults = Settings(_env_file=None)
    assert defaults.chat_web_enabled is True
    assert defaults.chat_app_enabled is False
    assert defaults.chat_desktop_enabled is False
    # Conversation is the newest and most powerful surface (it spends model budget
    # from a browser), so like app/desktop it ships off; an operator turns it on.
    assert defaults.chat_talk_enabled is False


async def test_the_bootstrap_token_cannot_read_the_archive(env) -> None:
    """The setup credential creates the first account; it is not an archive key."""
    env.current["subject"] = "operator"
    env.current["role"] = "owner"
    response = await env.client.get("/api/chat/sessions")
    assert response.status_code == 401
    assert response.json()["detail"] == "sign in with an account to read the archive"


async def test_a_member_grant_is_applied_before_the_limit(env) -> None:
    """Filtering after the query would hide an old grant behind newer sessions."""
    await env.memory.archive_message(
        session_key="qq:group:3", role="user", content="newest", adapter="onebot11"
    )
    rows = await env.memory.list_sessions(limit=1, session_keys=["qq:group:1"])
    assert [row["session_key"] for row in rows] == ["qq:group:1"]


async def test_a_disabled_member_cannot_read_the_archive(env) -> None:
    """The chat router resolves the account itself, so it needs its own guard.

    ``/api/accounts/me`` refusing a disabled account does not protect this surface: it
    is a different call site, and leaving it out is exactly how "disable" ends up
    meaning "no new logins" while the old cookie keeps reading.
    """
    from soapbot.memory.db import AccountRow

    env.current["account"] = env.member
    assert (await env.client.get("/api/chat/sessions")).status_code == 200

    async with env.database.write() as session:
        await session.execute(
            AccountRow.__table__.update()
            .where(AccountRow.id == env.member.id)
            .values(status="disabled")
        )

    assert (await env.client.get("/api/chat/sessions")).status_code == 401


# ---------------------------------------------------------------- history paging
# The forward cursor answers "what arrived since N" — the wrong question for a reader
# opening an old session. latest/before_id exist so the newest page is reachable at
# all; these tests pin the contract the two clients build their "load earlier" on.


async def _seed(session_key: str, count: int, memory: MemoryStore) -> list[int]:
    ids = []
    for i in range(count):
        ids.append(
            await memory.archive_message(
                session_key=session_key, role="user", content=f"m{i}", adapter="onebot11"
            )
        )
    return ids


async def test_latest_returns_the_newest_page_ascending(env) -> None:
    ids = await _seed("qq:group:1", 5, env.memory)
    response = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:1", "latest": "true", "limit": 2}
    )
    assert response.status_code == 200
    body = response.json()
    assert [row["id"] for row in body["messages"]] == ids[-2:]
    assert body["has_older"] is True


async def test_history_pages_carry_the_delivery_state(env) -> None:
    """A reopened session must still show which of its rows were refused or failed.

    The first screen and "load earlier" read these pages, not the forward cursor:
    a page without the delivery fields turned a rejected row into a normal one
    the moment the session was reopened.
    """
    for role, content, state, reason in (
        ("user", "refused", "rejected", "abuse_rate_limited"),
        ("assistant", "never sent", "send_failed", ""),
    ):
        await env.memory.archive_message(
            session_key="qq:group:1",
            role=role,
            content=content,
            adapter="web",
            state=state,
            reason=reason,
            client_id="c-page-1" if role == "user" else "",
        )
    newer = await env.memory.archive_message(
        session_key="qq:group:1", role="user", content="newer", adapter="web"
    )
    for params in ({"latest": "true"}, {"before_id": newer}):
        response = await env.client.get(
            "/api/chat/messages", params={"session_key": "qq:group:1", **params}
        )
        assert response.status_code == 200, params
        rows = {row["content"]: row for row in response.json()["messages"]}
        assert rows["refused"]["state"] == "rejected"
        assert rows["refused"]["reason"] == "abuse_rate_limited"
        assert rows["refused"]["client_id"] == "c-page-1"
        assert rows["never sent"]["state"] == "send_failed"
        if "newer" in rows:
            assert rows["newer"]["state"] == "ok"


async def test_latest_on_a_short_session_reports_no_older(env) -> None:
    """A page ending exactly at the first message must not leave a dead load button."""
    await _seed("qq:group:1", 2, env.memory)
    response = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:1", "latest": "true", "limit": 200}
    )
    assert response.json()["has_older"] is False


async def test_before_id_pages_backwards_through_history(env) -> None:
    ids = await _seed("qq:group:1", 6, env.memory)
    first = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:1", "latest": "true", "limit": 2}
    )
    oldest_on_page = first.json()["messages"][0]["id"]
    assert oldest_on_page == ids[-2]

    second = await env.client.get(
        "/api/chat/messages",
        params={"session_key": "qq:group:1", "before_id": oldest_on_page, "limit": 3},
    )
    body = second.json()
    assert [row["id"] for row in body["messages"]] == ids[-5:-2]
    # One row remains below this page (ids[-5] is the fifth of six).
    assert body["has_older"] is True

    third = await env.client.get(
        "/api/chat/messages",
        params={"session_key": "qq:group:1", "before_id": body["messages"][0]["id"], "limit": 3},
    )
    tail = third.json()
    # Everything remaining sits below this page and nothing sits below them: history
    # is exhausted, so the client hides the button.
    assert all(row["id"] < body["messages"][0]["id"] for row in tail["messages"])
    assert tail["has_older"] is False


async def test_paging_modes_are_mutually_exclusive(env) -> None:
    base = {"session_key": "qq:group:1"}
    for params in (
        {**base, "after_id": "1", "latest": "true"},
        {**base, "after_id": "1", "before_id": "5"},
        {**base, "latest": "true", "before_id": "5"},
    ):
        response = await env.client.get("/api/chat/messages", params=params)
        assert response.status_code == 400, params


async def test_latest_respects_session_isolation(env) -> None:
    env.current["account"] = env.member
    response = await env.client.get(
        "/api/chat/messages", params={"session_key": "qq:group:2", "latest": "true"}
    )
    # Same answer as the forward cursor: the member was not invited into group 2.
    assert response.status_code == 404

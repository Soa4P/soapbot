"""Logic regressions found by the read-only review pass (backend).

Each test pins one behaviour that was wrong before the fix: the guard counting every
message against the denial budget (an enumeration lockout on a normal conversation),
quota charged for free commands, reply/memory stages ignoring reply-only groups, the
history replaying refused/undelivered rows, non-ASCII credentials raising TypeError,
duplicate invite keys, and the env bootstrap staying locked with a stale marker.
"""

from __future__ import annotations

from types import SimpleNamespace

from soapbot.accounts.service import (
    create_invite,
    create_owner,
    list_memberships,
    redeem_invite,
)
from soapbot.ai.stages import SafetyStage
from soapbot.core.message import (
    EventType,
    IncomingMessage,
    MessageScene,
    MessageSegment,
    Sender,
)
from soapbot.core.pipeline import PipelineContext
from soapbot.core.ws_auth import token_matches
from soapbot.memory.db import Database
from soapbot.memory.stages import MemoryWriteStage, PersistReplyStage
from soapbot.memory.store import MemoryStore
from soapbot.security.audit import AuditLog
from soapbot.security.principal import Permission, PrincipalResolver
from soapbot.security.ratelimit import SlidingWindowLimiter
from soapbot.security.stages import GuardStage, ModelQuotaStage, require
from soapbot.security.tokens import BootstrapToken, bootstrap_for_data_dir


def _event(user_id: str = "20001") -> IncomingMessage:
    return IncomingMessage(
        adapter="onebot11",
        message_id="m1",
        scene=MessageScene.GROUP,
        sender=Sender(user_id=user_id, nickname="u", role="member"),
        segments=[MessageSegment.text("hi")],
        group_id="123456",
        self_id="10000",
        event_type=EventType.MESSAGE,
    )


def test_peek_does_not_record_a_hit() -> None:
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    # Asking "is this actor over budget" is not itself a hit.
    for _ in range(5):
        assert limiter.peek("k", now=100).allowed is True
    assert limiter.check("k", now=100).allowed is True
    assert limiter.check("k", now=101).allowed is True
    assert limiter.peek("k", now=102).limited is True


async def test_ordinary_messages_do_not_trip_the_denial_burst() -> None:
    """Six ordinary messages are not an enumeration burst."""
    stage = GuardStage(PrincipalResolver(), audit=AuditLog(), denial_limit=3, denial_window=60)
    for _ in range(6):
        result = await stage.run(PipelineContext(event=_event(), adapter=None))
        assert result.halt is False


async def test_permission_refusals_count_towards_the_denial_budget() -> None:
    stage = GuardStage(PrincipalResolver(), audit=AuditLog(), denial_limit=2, denial_window=60)
    for _ in range(2):
        ctx = PipelineContext(event=_event(), adapter=None)
        assert (await stage.run(ctx)).halt is False
        allowed, _ = require(ctx, Permission.RECALL_ANY)
        assert allowed is False

    # The third message in the window is the burst the counter exists for.
    result = await stage.run(PipelineContext(event=_event(), adapter=None))
    assert result.halt is True
    assert result.reason == "abuse_rate_limited"


async def test_quota_is_not_charged_for_free_commands() -> None:
    stage = ModelQuotaStage(calls=1, window_seconds=60.0)
    resolver = PrincipalResolver()
    for _ in range(3):
        ctx = PipelineContext(event=_event(), adapter=None)
        ctx.extras["principal"] = resolver.resolve(_event())
        ctx.model_reply = "help text"
        ctx.extras["skip_model"] = True
        result = await stage.run(ctx)
        assert result.halt is False
        assert ctx.model_reply == "help text"
        assert "quota_exceeded" not in ctx.extras

    # A real model call still spends the budget.
    first = PipelineContext(event=_event(), adapter=None)
    first.extras["principal"] = resolver.resolve(_event())
    await stage.run(first)
    assert "quota_exceeded" not in first.extras
    second = PipelineContext(event=_event(), adapter=None)
    second.extras["principal"] = resolver.resolve(_event())
    await stage.run(second)
    assert second.extras.get("quota_exceeded") is True


async def test_reply_and_memory_stages_skip_when_collection_is_off() -> None:
    class Boom:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"store touched with collection off: {name}")

    ctx = SimpleNamespace(extras={"memory_collect": False}, model_reply="hi")
    assert (await PersistReplyStage(Boom()).run(ctx)).halt is False
    assert "memories_stored" not in ctx.extras
    assert (await MemoryWriteStage(Boom(), Boom()).run(ctx)).halt is False


async def test_whitespace_only_reply_is_cleared_not_returned() -> None:
    ctx = SimpleNamespace(
        event=SimpleNamespace(trace_id="t"),
        locale="zh",
        model_reply="   \u200b\t ",
        extras={},
        outbound=None,
    )
    result = await SafetyStage().run(ctx)
    assert result.halt is True
    assert result.reason == "empty_after_safety"
    # Cleared: a truthy "   " made callers answer 200 with blank text.
    assert ctx.model_reply == ""


def test_non_ascii_credentials_simply_mismatch() -> None:
    assert token_matches("令牌", "令牌") is True
    assert token_matches("令牌", "not-it") is False
    token = BootstrapToken("令牌")
    assert token.redeem("其他") is False
    assert token.available is True


async def test_history_does_not_replay_refused_or_undelivered_rows(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'logic.db').as_posix()}")
    await db.init()
    try:
        store = MemoryStore(db)
        key = "onebot11:group:1"
        await store.archive_message(session_key=key, role="user", content="normal")
        await store.archive_message(
            session_key=key, role="user", content="refused", state="rejected", reason="guard"
        )
        await store.archive_message(
            session_key=key, role="assistant", content="undelivered",
            state="send_failed", reason="send_error",
        )
        await store.archive_message(session_key=key, role="assistant", content="delivered")
        rows = await store.history(key)
        assert [row["content"] for row in rows] == ["normal", "delivered"]
    finally:
        await db.close()


async def test_duplicate_invite_session_keys_are_stored_once(tmp_path) -> None:
    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'invite.db').as_posix()}")
    await db.init()
    try:
        owner = await create_owner(db, username="alice", password="correct horse battery")
        code = await create_invite(
            db, created_by=owner.id, session_keys=("qq:group:1", "qq:group:1")
        )
        member = await redeem_invite(
            db, code=code, username="bob", password="another long password"
        )
        assert await list_memberships(db, member.id) == ["qq:group:1"]
    finally:
        await db.close()


def test_env_bootstrap_regenerate_keeps_the_spent_configured_value_spent(tmp_path) -> None:
    configured = "configured-bootstrap-value"
    token = bootstrap_for_data_dir(tmp_path, configured=configured)
    assert token.redeem(configured) is True

    # revoke-all hands out a new in-memory token for this process. The configured value
    # stays spent across a restart (S-AUTH-02: it may have been exposed); rotating the
    # env value or `soapbot token --reset` re-arms login.
    token.regenerate()
    assert bootstrap_for_data_dir(tmp_path, configured=configured).available is False
    assert bootstrap_for_data_dir(tmp_path, configured="rotated-value").available is True

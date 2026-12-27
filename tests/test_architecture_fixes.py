"""Architectural boundaries: lock ownership, lifecycle cleanup, transactional ingest.

Each test pins one structural guarantee that the previous code only looked like it had:
a session-lock map that grew forever, shutdown that left slow dispatches running
against closed resources, scrypt hashing that ran on the event loop or under the
single SQLite write lock, an env write that blocked the loop on a thread lock, a
knowledge replacement that deleted first and embedded later, wake words frozen at
pipeline build time, and an approval notifier that stayed subscribed after stop.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from soapbot.accounts.service import create_invite, create_owner, redeem_invite
from soapbot.api.settings import _format_value
from soapbot.core import config_write
from soapbot.core.message import (
    EventType,
    IncomingMessage,
    MessageScene,
    MessageSegment,
    Sender,
)
from soapbot.core.pipeline import PipelineContext
from soapbot.core.runtime import BotRuntime
from soapbot.core.session import SessionLockManager
from soapbot.core.stages import StripWakeWordStage, WakePolicy
from soapbot.memory.db import Database
from soapbot.memory.store import KnowledgeBase


def _event(adapter: str = "mock", text: str = "hi") -> IncomingMessage:
    return IncomingMessage(
        adapter=adapter,
        message_id="m1",
        scene=MessageScene.GROUP,
        sender=Sender(user_id="20001", nickname="u"),
        segments=[MessageSegment.text(text)],
        group_id="123456",
        self_id="10000",
        event_type=EventType.MESSAGE,
    )


async def test_session_locks_are_dropped_when_the_last_holder_leaves() -> None:
    locks = SessionLockManager()
    async with locks.hold("qq:group:1"):
        assert locks.is_locked("qq:group:1")
    assert not locks.is_locked("qq:group:1")
    assert locks._locks == {}


async def test_a_queued_waiter_still_serialises_with_the_current_holder() -> None:
    locks = SessionLockManager()
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def first() -> None:
        async with locks.hold("s"):
            order.append("first-in")
            entered.set()
            await release.wait()
            order.append("first-out")

    async def second() -> None:
        async with locks.hold("s"):
            order.append("second-in")

    one = asyncio.create_task(first())
    await entered.wait()
    two = asyncio.create_task(second())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(one, two)

    assert order == ["first-in", "first-out", "second-in"]
    assert locks._locks == {}


async def test_drain_cancels_a_dispatch_that_outlives_the_timeout() -> None:
    """A handler too slow for drain must be cancelled, not left running after shutdown."""
    started = asyncio.Event()

    class _Slow:
        async def run(self, ctx):
            started.set()
            await asyncio.Event().wait()

    runtime = BotRuntime(pipeline=SimpleNamespace(run=_Slow().run))
    runtime.adapters["mock"] = SimpleNamespace(meta=SimpleNamespace(name="mock"))
    task = asyncio.create_task(runtime.dispatch(_event()))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    await asyncio.wait_for(runtime.drain(timeout=0.05), timeout=2.0)

    assert task.done()
    assert task.cancelled()


async def test_restarting_a_runtime_resubscribes_its_adapters() -> None:
    class _FakeAdapter:
        meta = SimpleNamespace(name="mock")

        def __init__(self) -> None:
            self.subscriptions = 0

        def on_event(self, handler):
            self.subscriptions += 1
            return lambda: None

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    adapter = _FakeAdapter()
    runtime = BotRuntime()
    await runtime.add_adapter(adapter)
    assert adapter.subscriptions == 1
    await runtime.start()
    await runtime.stop()
    assert runtime._unsubscribers == []
    await runtime.start()
    assert adapter.subscriptions == 2


async def test_runtime_stop_unsubscribes_the_approval_notifier() -> None:
    stopped: list[bool] = []

    class _Notifier:
        def stop(self) -> None:
            stopped.append(True)

    runtime = BotRuntime()
    runtime.approval_notifier = _Notifier()
    await runtime.stop()
    assert stopped == [True]
    assert runtime.approval_notifier is None


async def test_env_write_async_runs_the_locking_transaction_off_the_loop(
    monkeypatch, tmp_path
) -> None:
    seen: list[bool] = []
    main = threading.main_thread()

    def fake(path, updates):
        seen.append(threading.current_thread() is main)
        return ""

    monkeypatch.setattr(config_write, "write_env_updates", fake)
    await config_write.write_env_updates_async(tmp_path / ".env", {"A": "1"})
    assert seen == [False]


async def test_redeem_invite_hashes_outside_the_write_lock(tmp_path, monkeypatch) -> None:
    import soapbot.accounts.service as service

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'arch.db').as_posix()}")
    await db.init()
    try:
        owner = await create_owner(db, username="alice", password="correct horse battery")
        code = await create_invite(db, created_by=owner.id)
        real = service.hash_password
        observed: list[bool] = []

        def spy(password, *, salt=None):
            observed.append(db._write_lock.locked())
            return real(password, salt=salt)

        monkeypatch.setattr(service, "hash_password", spy)
        await redeem_invite(db, code=code, username="bob", password="another long password")
        assert observed == [False]
    finally:
        await db.close()


async def test_password_hashing_runs_off_the_event_loop(tmp_path, monkeypatch) -> None:
    import soapbot.accounts.service as service

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'hash.db').as_posix()}")
    await db.init()
    main = threading.main_thread()
    seen: list[bool] = []
    real_hash = service.hash_password
    real_verify = service.verify_password

    def hash_spy(password, *, salt=None):
        seen.append(threading.current_thread() is main)
        return real_hash(password, salt=salt)

    def verify_spy(password, salt_hex, expected_hex):
        seen.append(threading.current_thread() is main)
        return real_verify(password, salt_hex, expected_hex)

    monkeypatch.setattr(service, "hash_password", hash_spy)
    monkeypatch.setattr(service, "verify_password", verify_spy)
    try:
        await create_owner(db, username="alice", password="correct horse battery")
        from soapbot.accounts.service import authenticate

        assert await authenticate(db, username="alice", password="correct horse battery")
        assert seen == [False, False]
    finally:
        await db.close()


async def test_a_cancelled_replacement_leaves_the_old_document_intact(tmp_path) -> None:
    class _CancelledEmbedder:
        async def embed(self, chunks):
            raise asyncio.CancelledError()

    db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'kb.db').as_posix()}")
    await db.init()
    try:
        kb = KnowledgeBase(db, embedder=None)
        first = await kb.ingest_document("d1", "Doc", "original text")
        assert first["chunks"] >= 1

        kb._embedder = _CancelledEmbedder()
        with pytest.raises(asyncio.CancelledError):
            await kb.ingest_document("d1", "Doc", "replacement text")

        docs = await kb.list_documents()
        assert [d["doc_id"] for d in docs] == ["d1"]
        detail = await kb.document_detail("d1")
        assert detail is not None
        assert "original" in " ".join(chunk["content"] for chunk in detail["chunks"])
    finally:
        await db.close()


def test_env_values_reject_every_line_separator_dotenv_splits_on() -> None:
    # splitlines() splits these too; allowing one would inject a second KEY=VALUE line.
    for value in ["a\rb", "a\u2028b", "a\u2029b", "a\x85b", "a\vb", "a\fb"]:
        with pytest.raises(HTTPException):
            _format_value(value)
    assert _format_value("plain value") == "plain value"


def test_wake_policy_reads_live_wake_words() -> None:
    words = ["soapbot"]
    policy = WakePolicy(wake_words=["soapbot"], wake_words_provider=lambda: words)
    ctx = SimpleNamespace(event=_event(text="hey newword there"))
    assert policy.is_woken(ctx)[0] is False
    words.append("newword")
    assert policy.is_woken(ctx) == (True, "wake_word:newword")
    # Original positional order is preserved: the second argument is prefix_only.
    assert WakePolicy(["soapbot"], True).prefix_only is True
    # A failing provider degrades to the static list instead of failing the message.
    def broken() -> list[str]:
        raise RuntimeError("persona store unavailable")

    assert WakePolicy(wake_words=["keep"], wake_words_provider=broken).current_wake_words() == [
        "keep"
    ]


async def test_strip_wake_word_stage_reads_live_wake_words() -> None:
    words = ["soapbot"]
    stage = StripWakeWordStage(wake_words=["soapbot"], provider=lambda: words)
    words.append("hey")
    ctx = PipelineContext(event=_event(text="hey do it"), adapter=SimpleNamespace())
    await stage.run(ctx)
    assert ctx.extras["clean_segments"][0].plain() == " do it"

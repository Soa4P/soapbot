"""Durable trace index: compact rows, batching, retention, and what is *not* stored.

The SECURITY.md gap this closes was "traces are memory-only, so a six-month question
cannot be answered". The tests below pin the two halves of that claim: rows survive a
new store (durability), and the rows contain no conversation text (the privacy half,
which is the reason the durable index is summaries rather than traces).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from soapbot.core.trace import MessageTrace, StageTrace, TraceStore
from soapbot.core.trace_persistence import TracePersistence, snapshot
from soapbot.memory.db import Database
from soapbot.memory.trace_log import TraceLogStore


@pytest.fixture()
async def db(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'traces.db'}")
    await database.init()
    try:
        yield database
    finally:
        await database.close()


def _trace(**overrides) -> MessageTrace:
    trace = MessageTrace(
        trace_id=overrides.pop("trace_id", "t-1"),
        ts=overrides.pop("ts", 1_700_000_000.0),
        session_key=overrides.pop("session_key", "qq:group:123"),
        total_ms=overrides.pop("total_ms", 42.5),
        halted=overrides.pop("halted", False),
        halt_reason=overrides.pop("halt_reason", ""),
    )
    trace.stages = [
        StageTrace(name="guard", elapsed_ms=1.0, order=0),
        StageTrace(name="model", elapsed_ms=40.0, order=18),
    ]
    trace.chunks = ["这是回复正文", "第二句"]
    trace.extras = {"note": "some content"}
    return trace


# ------------------------------------------------------------------ snapshot shape


def test_snapshot_carries_summaries_and_no_content() -> None:
    row = snapshot(_trace(), boot_id="boot-1")
    assert row["slowest_stage"] == "model"
    assert row["slowest_ms"] == 40.0
    assert row["stage_count"] == 2
    assert row["boot_id"] == "boot-1"
    blob = repr(row)
    assert "这是回复正文" not in blob, "reply text must never reach the durable index"
    assert "some content" not in blob, "extras must never reach the durable index"
    assert "stages" not in row, "the per-stage list stays in the ring"


# ------------------------------------------------------------------ store


async def test_rows_survive_a_new_store_instance(db) -> None:
    store = TraceLogStore(db)
    await store.record([snapshot(_trace(), boot_id="boot-1")])
    # A fresh store, i.e. what the next process sees.
    rows = await TraceLogStore(db).query()
    assert len(rows) == 1
    assert rows[0]["trace_id"] == "t-1"
    assert rows[0]["halted"] is False
    assert rows[0]["boot_id"] == "boot-1"


async def test_query_filters_and_orders_newest_first(db) -> None:
    store = TraceLogStore(db)
    await store.record(
        [
            snapshot(_trace(trace_id="old", ts=1000.0, session_key="a")),
            snapshot(_trace(trace_id="new", ts=3000.0, session_key="b", halted=True)),
            snapshot(_trace(trace_id="mid", ts=2000.0, session_key="a")),
        ]
    )
    assert [r["trace_id"] for r in await store.query()] == ["new", "mid", "old"]
    assert [r["trace_id"] for r in await store.query(session_key="a")] == ["mid", "old"]
    assert [r["trace_id"] for r in await store.query(halted=True)] == ["new"]
    assert [r["trace_id"] for r in await store.query(since=1500.0)] == ["new", "mid"]
    assert [r["trace_id"] for r in await store.query(until=1500.0)] == ["old"]


async def test_retention_deletes_by_write_time_not_event_time(db) -> None:
    store = TraceLogStore(db)
    await store.record([snapshot(_trace(trace_id="future-ts", ts=time.time() + 86400 * 365))])
    # A row whose event clock is a year ahead is still purged once it is past the
    # retention window by write time — otherwise one skewed clock pins it forever.
    result = await store.purge(before=time.time() + 1)
    assert result.deleted == 1
    assert await store.count() == 0


async def test_purge_keeps_rows_inside_the_window(db) -> None:
    store = TraceLogStore(db)
    await store.record([snapshot(_trace())])
    result = await store.purge(before=time.time() - 86400)
    assert result.deleted == 0
    assert await store.count() == 1


# ------------------------------------------------------------------ persistence glue


async def test_the_store_enqueues_and_a_flush_writes(db) -> None:
    sink = TracePersistence(TraceLogStore(db), flush_interval=0.01)
    store = TraceStore()
    store.persistence = sink
    ctx = SimpleNamespace(
        event=SimpleNamespace(trace_id="t-9", session_key="qq:group:9"),
        started_at=time.time(),
        halted=True,
        halt_reason="wake",
        timings={"guard": 1.0, "model": 40.0},
        extras={},
    )
    store.on_processed(ctx)
    assert sink.stats()["queued"] == 1
    assert await sink.flush() == 1
    rows = await sink.store.query()
    assert rows[0]["trace_id"] == "t-9"
    assert rows[0]["halted"] is True
    assert rows[0]["halt_reason"] == "wake"
    assert rows[0]["boot_id"] == store.boot_id
    assert store.summary()["historical"] is True
    assert store.summary()["recoverable"] is False, "persisted rows are summaries, not replays"


async def test_a_full_queue_drops_the_oldest_and_reports_it() -> None:
    class _NoopStore:
        async def record(self, rows):  # pragma: no cover - never flushed here
            return len(rows)

        async def purge(self, *, before):  # pragma: no cover
            raise AssertionError("not used")

    sink = TracePersistence(_NoopStore(), queue_limit=2)  # type: ignore[arg-type]
    for index in range(3):
        sink.enqueue(_trace(trace_id=f"t-{index}"))
    stats = sink.stats()
    assert stats["queued"] == 2
    assert stats["dropped"] == 1
    # The newest rows are the ones an operator is looking for.
    assert [row["trace_id"] for row in sink._queue] == ["t-1", "t-2"]


async def test_a_failing_write_loses_the_batch_without_raising() -> None:
    class _BrokenStore:
        async def record(self, rows):
            raise OSError("disk full")

        async def purge(self, *, before):  # pragma: no cover
            raise AssertionError("not used")

    sink = TracePersistence(_BrokenStore(), flush_interval=0.01)  # type: ignore[arg-type]
    sink.enqueue(_trace())
    assert await sink.flush() == 0
    assert sink.stats()["failed_batches"] == 1
    assert sink.stats()["queued"] == 0, "a poisoned batch must not be requeued forever"


async def test_retention_zero_disables_purging() -> None:
    class _CountingStore:
        def __init__(self) -> None:
            self.purges = 0

        async def record(self, rows):  # pragma: no cover
            return len(rows)

        async def purge(self, *, before):
            self.purges += 1
            raise AssertionError("retention_days=0 must not purge")

    counting = _CountingStore()
    sink = TracePersistence(counting, retention_days=0)  # type: ignore[arg-type]
    await sink._purge()
    assert counting.purges == 0


async def test_start_runs_a_retention_pass_and_the_loop_flushes_and_stop_drains(db) -> None:
    sink = TracePersistence(TraceLogStore(db), flush_interval=0.01)
    await sink.start()
    try:
        sink.enqueue(_trace(trace_id="t-live"))
        deadline = time.monotonic() + 2.0
        while await sink.store.count() == 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert await sink.store.count() == 1, "the background loop must flush without help"
        assert sink.stats()["running"] is True
    finally:
        await sink.stop()
    assert sink.stats()["running"] is False
    # A row queued after the loop stopped still reaches disk on the final flush.
    sink.enqueue(_trace(trace_id="t-final"))
    await sink.stop()
    assert await sink.store.count() == 2


# ------------------------------------------------------------------ API


@pytest.fixture()
async def history_client(db, monkeypatch):
    """A bare app with only the pipeline router, an admin token-shaped caller, and a
    runtime whose trace store has a durable sink attached."""
    import httpx
    from fastapi import FastAPI

    from soapbot.api.auth import require_api_auth
    from soapbot.api.pipeline import router as pipeline_router

    traces = TraceStore()
    traces.persistence = TracePersistence(TraceLogStore(db), retention_days=180)
    monkeypatch.setattr("soapbot.app.get_runtime", lambda: SimpleNamespace(traces=traces))

    app = FastAPI()
    app.include_router(pipeline_router)

    async def fake_auth() -> dict[str, str]:
        return {"subject": "1", "role": "admin", "mode": "token"}

    app.dependency_overrides[require_api_auth] = fake_auth
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            traces=traces,
            sink=traces.persistence,
            override=fake_auth,
        )


async def test_history_route_is_not_shadowed_by_the_trace_id_route(history_client) -> None:
    """``/traces/history`` is declared before ``/traces/{trace_id}``; if it were not,
    FastAPI would match the dynamic route and the panel would answer 404 for a route
    that exists. This is the regression the declaration-order comment warns about."""
    await history_client.sink.store.record([snapshot(_trace(trace_id="db-1"))])
    response = await history_client.client.get("/api/pipeline/traces/history")
    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["trace_id"] for row in body["traces"]] == ["db-1"]
    assert body["detail"] == "metadata_only"
    assert body["retention_days"] == 180


async def test_history_says_503_when_no_durable_sink_is_attached(history_client) -> None:
    history_client.traces.persistence = None
    response = await history_client.client.get("/api/pipeline/traces/history")
    assert response.status_code == 503, "absent durable index is not an empty history"


async def test_history_requires_a_credential(history_client) -> None:
    from soapbot.api.auth import require_api_auth

    async def loopback_auth() -> dict[str, str]:
        # ``mode != token`` is what ``require_credential`` refuses: a loopback read
        # may view diagnostics but may not page through cross-session history.
        return {"subject": "", "role": "owner", "mode": "loopback"}

    history_client.app.dependency_overrides[require_api_auth] = loopback_auth
    response = await history_client.client.get("/api/pipeline/traces/history")
    assert response.status_code == 401

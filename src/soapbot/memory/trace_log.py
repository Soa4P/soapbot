"""Durable trace index: record, query and expire compact trace rows.

The in-memory ring in ``core/trace.py`` is the right tool for "what just happened"
and the wrong tool for "which decision, three months ago". This store is the second
half: it writes one small row per processed message and deletes rows past the
retention window, so an operator can answer "when was this refused / when did this
get slow" without keeping message content for months.

Three decisions worth stating:

* **Metadata only.** No text, no reply chunks, no per-stage list — see the column
  comments in ``memory/db.py::TraceLogRow``. Retention is what makes this a privacy
  question: the chat archive already stores content, and duplicating it into a
  diagnostics table would double the exposure for no diagnostic gain.
* **Batched, never on the hot path.** A row is enqueued in memory and flushed by
  :class:`soapbot.core.trace_persistence.TracePersistence`; the message path never
  waits on disk. The cost of the trade is that a hard crash loses the last seconds
  of rows, which the panel's ``recoverable`` signal already admits.
* **Retention is on ``created_at``.** Deleting by event ``ts`` would make one row
  with a skewed clock immortal; the write time is monotonic in practice and is what
  "keep six months" means operationally.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select

from soapbot.memory.db import Database, TraceLogRow

logger = logging.getLogger(__name__)


def _row_to_dict(row: TraceLogRow) -> dict[str, Any]:
    return {
        "trace_id": row.trace_id,
        "ts": row.ts,
        "session_key": row.session_key,
        "total_ms": round(row.total_ms, 3),
        "halted": bool(row.halted),
        "halt_reason": row.halt_reason,
        "slowest_stage": row.slowest_stage,
        "slowest_ms": round(row.slowest_ms, 3),
        "stage_count": row.stage_count,
        "boot_id": row.boot_id,
    }


@dataclass(slots=True)
class PurgeResult:
    deleted: int
    cutoff: float


class TraceLogStore:
    """CRUD over ``trace_log``. No content, no joins, no per-session state."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def record(self, rows: list[dict[str, Any]]) -> int:
        """Insert a batch. One transaction per batch, which is the whole point of
        batching: 50 individual commits would be 50 WAL fsyncs."""
        if not rows:
            return 0
        now = time.time()
        async with self.db.write() as session:
            session.add_all(
                [
                    TraceLogRow(
                        trace_id=str(row.get("trace_id", ""))[:64],
                        ts=float(row.get("ts", 0.0)),
                        session_key=str(row.get("session_key", ""))[:128],
                        total_ms=float(row.get("total_ms", 0.0)),
                        halted=1 if row.get("halted") else 0,
                        halt_reason=str(row.get("halt_reason", ""))[:64],
                        slowest_stage=str(row.get("slowest_stage", ""))[:32],
                        slowest_ms=float(row.get("slowest_ms", 0.0)),
                        stage_count=int(row.get("stage_count", 0)),
                        boot_id=str(row.get("boot_id", ""))[:32],
                        created_at=now,
                    )
                    for row in rows
                ]
            )
        return len(rows)

    async def query(
        self,
        *,
        limit: int = 100,
        since: float | None = None,
        until: float | None = None,
        session_key: str | None = None,
        halted: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Newest first. Bounded by ``limit``; there is no unbounded read path."""
        statement = select(TraceLogRow)
        if since is not None:
            statement = statement.where(TraceLogRow.ts >= since)
        if until is not None:
            statement = statement.where(TraceLogRow.ts <= until)
        if session_key:
            statement = statement.where(TraceLogRow.session_key == session_key)
        if halted is not None:
            statement = statement.where(TraceLogRow.halted == (1 if halted else 0))
        statement = statement.order_by(TraceLogRow.ts.desc(), TraceLogRow.id.desc())
        statement = statement.limit(max(1, min(int(limit), 500)))
        async with self.db.session_factory()() as session:
            rows = (await session.execute(statement)).scalars().all()
        return [_row_to_dict(row) for row in rows]

    async def count(self) -> int:
        async with self.db.session_factory()() as session:
            return int(
                (await session.execute(select(func.count()).select_from(TraceLogRow))).scalar()
                or 0
            )

    async def purge(self, *, before: float) -> PurgeResult:
        """Delete rows written before ``before`` (a unix timestamp).

        Returns the count so the caller can log a retention pass that actually did
        something, instead of a daily "purged 0 rows" line that hides a broken cutoff.
        """
        async with self.db.write() as session:
            result = await session.execute(
                delete(TraceLogRow).where(TraceLogRow.created_at < float(before))
            )
            deleted = int(result.rowcount or 0)
        return PurgeResult(deleted=deleted, cutoff=float(before))

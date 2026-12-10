"""Batched writer that moves traces from the in-memory ring into SQLite.

The ring in ``core/trace.py`` is deliberately lossy: it answers "what just happened"
and forgets on restart. The durable index (``memory/trace_log.py``) answers "which
decision, when" across restarts and for months. This module joins them without
putting a database write on the message path.

Design choices:

* **Enqueue is synchronous and never blocks.** ``on_processed`` runs inside the bus
  handler that has already delivered the reply; waiting for a WAL commit there would
  add disk latency to delivery. The queue is a bounded deque, and when it is full the
  *oldest* row is dropped — the newest trace is the one an operator is most likely
  looking for, and a diagnostics buffer that stalls the bot is worse than one that
  loses a row.
* **One transaction per batch.** Fifty rows per commit is the difference between one
  fsync and fifty.
* **Retention is a periodic delete, not a per-row check.** A daily pass keyed on
  ``created_at`` keeps the table at a bounded size without a write amplification tax
  on every insert.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from soapbot.memory.trace_log import TraceLogStore

if TYPE_CHECKING:  # pragma: no cover - typing only
    from soapbot.core.trace import MessageTrace

logger = logging.getLogger(__name__)

#: Rows buffered before the oldest is dropped. At ~150 bytes a row this is ~150 KB of
#: worst-case memory, and several minutes of headroom for a bot processing tens of
#: messages a second between flushes.
DEFAULT_QUEUE_LIMIT = 1000
DEFAULT_BATCH_SIZE = 50
DEFAULT_FLUSH_INTERVAL = 2.0
#: Six months, as required for "who reviewed which decision" queries. ``0`` disables
#: expiry, which is only sensible for a deployment with its own external retention.
DEFAULT_RETENTION_DAYS = 180
DEFAULT_PURGE_INTERVAL = 6 * 3600.0


def snapshot(trace: MessageTrace, *, boot_id: str = "", now: float | None = None) -> dict[str, Any]:
    """Reduce a trace to the columns the durable index stores.

    Explicit field list, not a dict comprehension over ``to_dict``: ``to_dict`` grows
    fields for the panel, and a new one silently becoming a persisted column is how a
    diagnostics table turns into a content archive.
    """
    slowest = trace.slowest() or {}
    return {
        "trace_id": trace.trace_id,
        "ts": float(trace.ts),
        "session_key": trace.session_key,
        "total_ms": float(trace.total_ms),
        "halted": bool(trace.halted),
        "halt_reason": trace.halt_reason,
        "slowest_stage": str(slowest.get("name", "")),
        "slowest_ms": float(slowest.get("elapsed_ms", 0.0)),
        "stage_count": len(trace.stages),
        "boot_id": boot_id,
    }


class TracePersistence:
    """Queue + background flusher + retention pass."""

    def __init__(
        self,
        store: TraceLogStore,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        queue_limit: int = DEFAULT_QUEUE_LIMIT,
        purge_interval: float = DEFAULT_PURGE_INTERVAL,
    ) -> None:
        if retention_days < 0:
            raise ValueError("retention_days must not be negative")
        self.store = store
        self.retention_days = retention_days
        self.batch_size = max(1, batch_size)
        self.flush_interval = max(0.1, flush_interval)
        self.queue_limit = max(1, queue_limit)
        self.purge_interval = max(60.0, purge_interval)
        self._queue: deque[dict[str, Any]] = deque(maxlen=queue_limit)
        self._task: asyncio.Task[None] | None = None
        self._last_purge = 0.0
        self.written = 0
        self.dropped = 0
        self.purged = 0
        self.failed_batches = 0

    # ------------------------------------------------------------------ producer

    def enqueue(self, trace: MessageTrace, *, boot_id: str = "") -> None:
        """Never raises: a diagnostics sink that breaks delivery is worse than none."""
        try:
            if self._queue.maxlen is not None and len(self._queue) >= self._queue.maxlen:
                # Append below evicts the oldest; count the eviction so ``stats``
                # reports the loss instead of a queue that silently forgets.
                self.dropped += 1
            self._queue.append(snapshot(trace, boot_id=boot_id))
        except Exception:  # pragma: no cover - defensive
            logger.debug("trace enqueue failed", exc_info=True)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._task is not None:
            return
        await self._purge()
        self._task = asyncio.create_task(self._run(), name="trace-persistence")

    async def stop(self, *, timeout: float = 5.0) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        # Final flush after the cancel: rows buffered during the last interval must
        # not be lost on a clean shutdown — an unclean one already loses them.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.flush(), timeout=timeout)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.flush_interval)
            try:
                await self.flush()
                if time.monotonic() - self._last_purge >= self.purge_interval:
                    await self._purge()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - loop must survive a bad flush
                logger.warning("trace persistence flush failed", exc_info=True)

    # ------------------------------------------------------------------ work

    async def flush(self) -> int:
        """Write queued rows in batches. Returns the number written this call."""
        written = 0
        while self._queue:
            batch = [self._queue.popleft() for _ in range(min(self.batch_size, len(self._queue)))]
            try:
                written += await self.store.record(batch)
            except Exception as exc:
                self.failed_batches += 1
                logger.warning("trace batch of %d rows lost: %s", len(batch), exc)
        self.written += written
        return written

    async def _purge(self) -> None:
        self._last_purge = time.monotonic()
        if self.retention_days <= 0:
            return
        cutoff = time.time() - self.retention_days * 86400
        try:
            result = await self.store.purge(before=cutoff)
        except Exception as exc:  # pragma: no cover - retention must not stop the bot
            logger.warning("trace retention pass failed: %s", exc)
            return
        self.purged += result.deleted
        if result.deleted:
            logger.info(
                "trace retention: deleted %d rows older than %d days",
                result.deleted,
                self.retention_days,
            )

    # ------------------------------------------------------------------ reporting

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "retention_days": self.retention_days,
            "queued": len(self._queue),
            "queue_limit": self.queue_limit,
            "written": self.written,
            "dropped": self.dropped,
            "purged": self.purged,
            "failed_batches": self.failed_batches,
            "running": self._task is not None and not self._task.done(),
        }

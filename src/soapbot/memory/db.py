"""Database layer: async SQLAlchemy + SQLite (FTS5 + vector BLOBs).

Design decisions worth stating:

* **SQLite, not Postgres.** Single-process bot; a file DB means zero ops. FTS5
  ships compiled into the standard Python SQLite build, so BM25 search needs no
  extra service.
* **Vectors as BLOB + numpy cosine.** For a single group bot the corpus is
  thousands of rows, not millions. Brute-force cosine in numpy is faster than
  the overhead of any vector DB, and it removes a dependency. The scan is
  batched in ``memory/vectors.py``: callers read only ``(id, blob, dim)``, do
  one matrix multiply, then fetch display columns for the top-N ids.
* **Append-only message archive.** Conversation history is never mutated; the
  compressed view is derived. That is what makes "回溯" (recall) actually work:
  the original turns are still there even after compression folded them.
* **Version table instead of Alembic.** The migration surface is small and this
  keeps startup deterministic without a CLI step.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BLOB,
    Float,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 8

#: How long SQLite waits for a competing writer before giving up, in seconds.
#:
#: Five seconds is generous for a bot whose writes are single-row inserts, and it is
#: the difference between "the second writer retries and succeeds" and "the second
#: writer raises immediately". Applied per connection — see ``Database.__init__``.
_BUSY_TIMEOUT_S = 5.0


def redacted_db_url(url: str) -> str:
    """The database URL with any password removed, for logs and CLI output.

    ``str(engine.URL)`` renders the password in clear; a careless log line or a
    ``print`` on the migrate path therefore leaks it to whoever reads the journal.
    The SQLite path this project ships with has no credentials and is unchanged.
    """
    from sqlalchemy.engine import make_url

    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        # Not a SQLAlchemy URL (or a malformed one): strip the common userinfo form
        # rather than echoing the whole string unredacted.
        return re.sub(r"(://[^:/@\s]+):[^@\s]*@", r"\1:***@", url)


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.now(UTC)


class MessageRow(Base):
    """Raw inbound/outbound archive. Append-only."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_key: Mapped[str] = mapped_column(String(128), index=True)
    adapter: Mapped[str] = mapped_column(String(32), default="")
    scene: Mapped[str] = mapped_column(String(16), default="group")
    group_id: Mapped[str] = mapped_column(String(64), default="")
    user_id: Mapped[str] = mapped_column(String(64), default="")
    user_name: Mapped[str] = mapped_column(String(128), default="")
    role: Mapped[str] = mapped_column(String(16), default="user")
    content: Mapped[str] = mapped_column(Text, default="")
    image_desc: Mapped[str] = mapped_column(Text, default="")
    message_id: Mapped[str] = mapped_column(String(64), default="")
    #: Client-generated id for an optimistic web-talk bubble (schema v8). The row echoes
    #: it so a send whose POST answer was lost finds its archive copy without matching
    #: on text — two sends of the same text are two messages. NULL on legacy/QQ rows.
    client_id: Mapped[str | None] = mapped_column(String(64), default=None)
    # Deliberately not indexed: no DB query filters on it (traces live in an in-memory
    # ring, ``core/trace.py``). An index here would cost a write on every archived
    # message and never be read.
    trace_id: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    #: Delivery state, added in schema version 6. ``NULL`` is a legacy row written
    #: before the column existed and is read as ``ok``. Values:
    #: ``ok`` / ``send_failed`` (model replied, delivery to the platform failed) /
    #: ``rejected`` (the pipeline refused the message; ``reason`` carries the short
    #: token). Client-side "sending" is an optimistic UI state and never stored.
    state: Mapped[str | None] = mapped_column(String(16), default=None)
    reason: Mapped[str | None] = mapped_column(String(64), default=None)

    __table_args__ = (
        Index("ix_messages_session_time", "session_key", "created_at"),
        # ``MemoryStore.find_message`` filters on exactly this pair and orders by id;
        # without it the lookup used ``ix_messages_session_key`` and then scanned every
        # message in that session to match message_id. Added in schema version 2, so
        # ``migrations`` must create it for databases that already exist.
        Index("ix_messages_session_message", "session_key", "message_id"),
    )


class MemoryRow(Base):
    """Long-term memory units.

    ``layer`` distinguishes the three stores:
      * ``episodic`` — "on 2026-10-20 in group X, Y said Z"
      * ``semantic`` — distilled facts/preferences ("小明喜欢猫")
      * ``working``  — short-lived scratch state (also mirrored in SessionStore)
    """

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    layer: Mapped[str] = mapped_column(String(16), default="semantic", index=True)
    scope: Mapped[str] = mapped_column(String(128), default="", index=True)
    """Session key or group id the memory belongs to; '' = global."""
    subject: Mapped[str] = mapped_column(String(128), default="")
    """Who/what the memory is about (user id, topic)."""
    content: Mapped[str] = mapped_column(Text, default="")
    keywords: Mapped[str] = mapped_column(Text, default="")
    importance: Mapped[float] = mapped_column(Float, default=0.5, index=True)
    embedding: Mapped[bytes | None] = mapped_column(BLOB, nullable=True)
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0)
    source_message_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    accessed_at: Mapped[float] = mapped_column(Float, default=0.0)
    access_count: Mapped[int] = mapped_column(Integer, default=0)
    #: Retired facts stay on disk. Deleting them would make "why did the bot believe
    #: this last month" unanswerable, and the archive is what a rollback restores.
    archived: Mapped[int] = mapped_column(Integer, default=0, index=True)


class SceneCardRow(Base):
    """The per-scene index card: a bounded, always-injectable map of a conversation.

    One row per scope, replaced rather than appended. A card is a *view* of the memories
    in its scope, so keeping history would mean keeping stale maps and having to decide
    which one is current — a decision with no right answer and a wrong one that is easy
    to make.
    """

    __tablename__ = "scene_cards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(256), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    topics: Mapped[str] = mapped_column(Text, default="")
    """Newline-joined. A separate table would be normalised and pointless: the list is
    read whole, written whole, and never queried by element."""
    people: Mapped[str] = mapped_column(Text, default="")
    memory_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)


class ScenePortraitRow(Base):
    """The per-scene portrait: slow-changing, evidence-derived understanding.

    Separate from :class:`SceneCardRow` because the lifetimes differ. The card changes
    every turn and is always injected; the portrait changes rarely, costs more to build,
    and is injected only when relevant.
    """

    __tablename__ = "scene_portraits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    headline: Mapped[str] = mapped_column(Text, default="")
    themes: Mapped[str] = mapped_column(Text, default="")
    tone: Mapped[str] = mapped_column(String(64), default="")
    recurring_questions: Mapped[str] = mapped_column(Text, default="")
    memory_count: Mapped[int] = mapped_column(Integer, default=0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    """0..1, from how much evidence the portrait rests on. Stored rather than recomputed
    so a reader can decide whether to trust the portrait without re-reading its inputs."""
    updated_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)


class SceneLinkRow(Base):
    """A typed, directed edge between two memories — the ``[[wikilink]]``.

    ``kind`` is a string column holding a value from a closed set
    (:data:`soapbot.memory.scene.LINK_KINDS`). Not an enum column because SQLite has no
    native enum and a CHECK constraint would need a migration to extend; the validation
    lives where the vocabulary is defined.
    """

    __tablename__ = "scene_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[int] = mapped_column(Integer, index=True)
    target_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(32), default="same_topic", index=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (
        # The pair plus kind is the identity of an edge. Without the constraint, repeated
        # extraction of the same fact would add a new row each time and ``neighbours``
        # would return the same id many times over.
        Index("uq_scene_link", "source_id", "target_id", "kind", unique=True),
    )


class KnowledgeRow(Base):
    """RAG document chunks."""

    __tablename__ = "knowledge"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    doc_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(256), default="")
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    content: Mapped[str] = mapped_column(Text, default="")
    embedding: Mapped[bytes | None] = mapped_column(BLOB, nullable=True)
    embedding_dim: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)


class SummaryRow(Base):
    """Rolling conversation summaries, so compression survives restarts."""

    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_key: Mapped[str] = mapped_column(String(128), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    folded_message_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: Which slice of L0 this summary describes, and what produced it.
    #: A summary without a window cannot be rebuilt or checked against the archive;
    #: a summary without a model name cannot be re-derived after a model change.
    window_start: Mapped[float] = mapped_column(Float, default=0.0)
    window_end: Mapped[float] = mapped_column(Float, default=0.0)
    model: Mapped[str] = mapped_column(String(64), default="")


class MemorySelfNoteRow(Base):
    """L4: short notes the bot writes to itself about how it has been behaving.

    Deliberately capped and deduplicated. The failure mode of a self-note store is
    a thousand near-identical sentences that crowd out the actual conversation, so
    ``norm`` carries a unique index and the writer evicts by age rather than growing.
    """

    __tablename__ = "memory_self_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    content: Mapped[str] = mapped_column(Text, default="")
    #: Whitespace/case-normalised copy used only for the uniqueness check.
    norm: Mapped[str] = mapped_column(String(256), default="")
    source_session: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)

    __table_args__ = (Index("uq_self_note_norm", "norm", unique=True),)


class MemoryArtifactRow(Base):
    """L3: an index entry for something the bot produced.

    The body lives in ``data/artifacts`` and this row only points at it. Storing the
    bytes in SQLite would make the database grow without bound and make a truncated
    artifact indistinguishable from a missing one; ``sha256`` is what lets a reader
    verify the file still is what was written.
    """

    __tablename__ = "memory_artifacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    title: Mapped[str] = mapped_column(String(256), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    path: Mapped[str] = mapped_column(String(512), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)


class MemoryTimelineRow(Base):
    """One chronological event, shared by chat, tools, plugins and artifacts.

    The point is that "what happened recently" has a single answer regardless of
    which subsystem produced the event. Per-subsystem logs answer different questions
    and cannot be merged after the fact.
    """

    __tablename__ = "memory_timeline"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(24), default="chat", index=True)
    ref: Mapped[str] = mapped_column(String(128), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    session_key: Mapped[str] = mapped_column(String(128), default="", index=True)
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)

    __table_args__ = (Index("ix_timeline_session_time", "session_key", "created_at"),)


class TraceLogRow(Base):
    """Compact, metadata-only record of one processed message.

    ``core/trace.py`` keeps the last few hundred full traces in memory, which answers
    "which stage was slow just now" and loses everything on restart. The requirement
    this table serves is different: answer "which decision, when" for months, which
    means a row has to survive a restart and be cheap enough to keep for that long.

    What is **not** here is the point of the table: no message text, no reply chunks,
    no ``extras``, no per-stage list. The four summary fields (total, slowest stage,
    stage count, halt reason) are what a "why was this slow / why was this refused"
    query needs; everything else is either content or noise at six-month volume.
    Correlation back to audit rows is by ``trace_id``, which the message archive and
    the audit log already carry.
    """

    __tablename__ = "trace_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trace_id: Mapped[str] = mapped_column(String(64), default="")
    ts: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    """When the message was processed (event time), not when the row was written."""
    session_key: Mapped[str] = mapped_column(String(128), default="")
    total_ms: Mapped[float] = mapped_column(Float, default=0.0)
    halted: Mapped[int] = mapped_column(Integer, default=0)
    halt_reason: Mapped[str] = mapped_column(String(64), default="")
    slowest_stage: Mapped[str] = mapped_column(String(32), default="")
    slowest_ms: Mapped[float] = mapped_column(Float, default=0.0)
    stage_count: Mapped[int] = mapped_column(Integer, default=0)
    boot_id: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    """Write time. Retention keys on this, not on ``ts``: a clock skew that puts an
    event in the future must not make its row immortal."""

    __table_args__ = (
        # Retention deletes by created_at; the cursor for history reads is ts.
        Index("ix_trace_log_session_time", "session_key", "ts"),
        Index("ix_trace_log_trace", "trace_id"),
    )


class SpendRequestRow(Base):
    """Spend authorisation requests (Wave 5).

    Note what is *absent*: no payee account, no card token, no payment
    credential, no "executed" flag. This table records that a human asked and
    another human agreed. Nothing here can move money, and no column was added
    "for later" — a dormant ``paid_at`` column is how a ledger gradually becomes
    a payment system without anyone deciding to build one.

    ``amount_minor`` is an integer count of minor units (fen/cents). Storing money
    as ``Float`` would let the sum of approved rows drift from the recorded total.
    """

    __tablename__ = "spend_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    amount_minor: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    purpose: Mapped[str] = mapped_column(Text, default="")
    session_key: Mapped[str] = mapped_column(String(128), index=True)
    """Scope the request belongs to; requests are never readable across scopes."""
    requester_id: Mapped[str] = mapped_column(String(64), default="")
    requester_name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    period: Mapped[str] = mapped_column(String(16), default="", index=True)
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    expires_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    decided_at: Mapped[float] = mapped_column(Float, default=0.0)
    decided_by: Mapped[str] = mapped_column(String(64), default="")
    decision_note: Mapped[str] = mapped_column(Text, default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (
        Index("ix_spend_scope_period", "session_key", "period", "status"),
        Index("ix_spend_pending_expiry", "status", "expires_at"),
        # Replay protection at the storage layer, not just in Python. A retried
        # command (user double-taps, adapter resends, operator re-runs) must map to
        # the same request instead of creating a second reservation. SQLite treats
        # NULLs as distinct in a UNIQUE index, so requests without a key are
        # unaffected.
        Index("uq_spend_idempotency", "session_key", "idempotency_key", unique=True),
    )


class AccountRow(Base):
    """A human account that may read the archive.

    Separate from ``principal``/``Role``: those describe *chat participants*
    (QQ users), this describes *operators of the web/app clients*. Conflating them
    would let a QQ group admin silently become a panel administrator.
    """

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(128), default="")
    salt: Mapped[str] = mapped_column(String(64), default="")
    #: ``owner`` or ``member``. Mapped to the existing Role enum when signing tokens.
    role: Mapped[str] = mapped_column(String(16), default="member")
    status: Mapped[str] = mapped_column(String(16), default="active", index=True)
    created_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    last_login_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: QQ platform user id this account is bound to (unified chat). ``NULL``/empty
    #: means unbound. Unique and nullable: SQLite unique indexes allow many NULLs, so
    #: unbound accounts never collide. Set only by the owner via the accounts API —
    #: the binding is the trust link that lets a QQ private conversation join the
    #: account's unified session (see ``docs/chat-archive.md``).
    qq_user_id: Mapped[str | None] = mapped_column(String(32), default=None)

    __table_args__ = (Index("uq_accounts_qq_user", "qq_user_id", unique=True),)


class AccountInviteRow(Base):
    """Invite-only registration. Only the hash is stored, never the code."""

    __tablename__ = "account_invites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(16), default="member")
    expires_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    max_uses: Mapped[int] = mapped_column(Integer, default=1)
    used: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: Comma-separated session keys granted on redemption. Empty means "no sessions
    #: yet" — the owner must grant later; never "all sessions".
    session_keys: Mapped[str] = mapped_column(Text, default="")


class ChatMembershipRow(Base):
    """Which archive sessions an account may read.

    The archive is the bot's own conversation history; without this table every
    logged-in account could page through every group. Absence of a row is denial.
    """

    __tablename__ = "chat_memberships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    session_key: Mapped[str] = mapped_column(String(128), index=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)

    __table_args__ = (Index("uq_chat_membership", "account_id", "session_key", unique=True),)


class SchemaVersion(Base):
    __tablename__ = "schema_version"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=0)
    applied_at: Mapped[float] = mapped_column(Float, default=0.0)


class Database:
    def __init__(self, url: str) -> None:
        self.url = url
        # NullPool is mandatory here, not an optimisation. With the default
        # QueuePool, SQLAlchemy may hand the *same* aiosqlite connection to two
        # concurrent sessions; because aiosqlite multiplexes every statement
        # through one background thread, that surfaces as
        #   "Method 'close()' can't be called here; method '_prepare_impl()' is
        #    already in progress"
        # A fresh connection per checkout plus WAL (readers don't block the
        # writer) makes concurrent pipeline writes and WebUI reads safe.
        self.engine: AsyncEngine = create_async_engine(
            url,
            echo=False,
            future=True,
            poolclass=NullPool,
            # ``busy_timeout`` and ``journal_mode`` are *per connection* pragmas, and
            # ``init()`` only ever ran them on one connection. With NullPool every
            # checkout is a brand-new connection, so the timeout was back to SQLite's
            # default of zero and a second writer failed instantly with
            # "database is locked" — which is exactly what passive mode produced, since
            # it archives on the same path the answering write runs on. Setting them on
            # connect applies them to every connection, which is what the comment above
            # already claimed WAL was doing.
            connect_args={"timeout": _BUSY_TIMEOUT_S},
        )
        self._session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self._write_lock = asyncio.Lock()
        """Serialises transactions that write. See :meth:`write`."""
        self._checkpoint_lock = asyncio.Lock()
        """Serialises ``wal_checkpoint(TRUNCATE)`` calls.

        Overlapping checkpoints from two connections are the WAL-reset race fixed in
        SQLite 3.51.3 (backported to 3.44.6 / 3.50.7): a checkpoint that resets the log
        while another connection is resetting it can skip a committed page, silently
        losing an acknowledged write. This interpreter bundles an older SQLite, and the
        delete path checkpoints after every delete, so two concurrent ``/forget`` calls
        would otherwise be a live pair. One lock turns that into a queue.
        """
        self._write_owner: asyncio.Task[Any] | None = None
        """The task currently inside :meth:`write`, used to detect reentry."""

        from sqlalchemy import event

        @event.listens_for(self.engine.sync_engine, "connect")
        def _per_connection_pragmas(dbapi_conn, _record) -> None:  # pragma: no cover
            cursor = dbapi_conn.cursor()
            try:
                # PRAGMA arguments cannot be bound as parameters. Written out rather
                # than formatted so the call is plainly a constant to static SQL gates;
                # keep 5000 in step with _BUSY_TIMEOUT_S (5.0 s); a test pins the value.
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA secure_delete=ON")
            finally:
                cursor.close()

    async def init(self) -> None:
        async with self.engine.begin() as conn:
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA synchronous=NORMAL",
                "PRAGMA busy_timeout=5000",
                "PRAGMA foreign_keys=ON",
            ):
                try:
                    await conn.execute(text(pragma))
                except Exception as exc:
                    logger.debug("pragma skipped (%s): %s", pragma, exc)
            await conn.run_sync(Base.metadata.create_all)
            await self._create_fts(conn)
            # Migrations run inside the same transaction as create_all, so a database
            # that fails halfway through an upgrade is left at its previous version
            # rather than at a mixture of two schemas.
            from soapbot.memory.migrations import migrate

            await migrate(conn, target=SCHEMA_VERSION)
        logger.info("database ready: %s", redacted_db_url(self.url))

    async def _create_fts(self, conn) -> None:
        """FTS5 virtual tables for BM25 keyword search.

        Uses ``content=''`` (contentless) tables: we store the text in our own
        tables and only mirror it for indexing, so there is a single source of
        truth for the content and no duplication drift.
        """
        for name, table in (
            ("messages_fts", "messages"),
            ("memories_fts", "memories"),
            ("knowledge_fts", "knowledge"),
        ):
            try:
                await conn.execute(
                    text(
                        f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5("
                        "content, row_id UNINDEXED, tokenize='unicode61')"
                    )
                )
            except Exception as exc:
                # FTS5 should always be available in CPython's bundled SQLite,
                # but degrade to vector-only search rather than refusing to boot.
                logger.error("FTS5 unavailable for %s (%s); keyword search disabled", table, exc)
                continue
            try:
                # Core PRAGMA secure_delete=ON does not configure FTS5's per-table
                # secure-delete handling; set it explicitly for the index too.
                await conn.execute(
                    text(f"INSERT INTO {name}({name}, rank) VALUES('secure-delete', 1)")
                )
            except Exception as exc:  # pragma: no cover - old SQLite without the option
                logger.warning("FTS5 secure-delete not enabled for %s (%s)", name, exc)

    async def schema_version(self) -> int:
        """The recorded schema version, for the settings page and health output.

        Read back from the table rather than reported from ``SCHEMA_VERSION``: the
        interesting number is what the *file* contains, not what this build wants.
        A mismatch is precisely the state an operator needs to see.
        """
        from soapbot.memory.migrations import current_version

        async with self.engine.begin() as conn:
            found = await current_version(conn)
        return int(found or 0)

    async def session(self) -> AsyncIterator[AsyncSession]:
        """A read-only session for callers that only query.

        Writes MUST go through :meth:`write`: this generator does not commit, so an
        insert made here is rolled back by ``AsyncSession.__aexit__`` with no error —
        exactly the silent-loss failure that ``write`` was changed to prevent. Kept as
        a dependency-shaped helper for embedders, not used by the stores.
        """
        async with self._session_factory() as session:
            yield session

    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        return self._session_factory

    @asynccontextmanager
    async def write(self) -> AsyncIterator[AsyncSession]:
        """One unit of work: a serialised session that commits or rolls back itself.

        SQLite admits exactly one writer. ``busy_timeout`` makes the *loser* wait, but
        under aiosqlite that wait happens on the connection's background thread while
        the event loop keeps starting more writers — so a burst turns into a queue of
        threads all polling the same lock, and the ones that time out raise
        ``database is locked``. Measured: 150 concurrent archives produced 14–17
        failures even with ``busy_timeout=5000`` in force.

        One asyncio lock in front of the write path removes the contention instead of
        negotiating it. Readers are untouched and still run concurrently under WAL.

        The transaction boundary is here, not in each caller. Previously every store
        method had to remember ``await session.commit()``; forgetting it was silent —
        ``AsyncSession.__aexit__`` closes the session and rolls the transaction back,
        so the write simply vanished with no exception and no log line. Committing
        centrally makes "a write happened" a property of the context manager rather
        than of whichever method happened to be edited last. On any exception the
        same boundary rolls back explicitly instead of relying on ``close()`` to do
        it as a side effect.
        """
        # Refuse reentry instead of deadlocking. The lock is not reentrant, so a nested
        # ``async with db.write()`` — the obvious way to make "rebuild then persist"
        # atomic — would block forever with no error, no log line, and no traceback: the
        # task simply stops. Raising turns a silent hang into a bug report.
        #
        # Checked against the *owning task*, not ``lock.locked()``: the lock being held by
        # another coroutine is ordinary contention that must wait, and treating it as
        # reentry would turn every concurrent write into a crash.
        current = asyncio.current_task()
        if self._write_owner is not None and self._write_owner is current:
            raise RuntimeError(
                "Database.write() is not reentrant: a nested write would deadlock. "
                "Pass the session down instead of opening a second write transaction."
            )
        async with self._write_lock:
            self._write_owner = current
            try:
                async with self._session_factory() as session:
                    try:
                        yield session
                        await session.commit()
                    except BaseException:
                        # BaseException, not Exception: a cancelled archive must not leave
                        # a half-written transaction behind for the next writer to inherit.
                        # A rollback that itself fails (lost connection, cancellation
                        # already delivered) must not replace the original error with a
                        # confusing one.
                        with suppress(Exception):
                            await session.rollback()
                        raise
            finally:
                self._write_owner = None

    async def checkpoint(self) -> None:
        """Fold the write-ahead log back into the database and truncate it.

        Deleted rows are not gone from disk when the transaction commits: their bytes
        sit in ``-wal`` (and in free pages) until a checkpoint copies the surviving
        pages across and resets the log. Without this, ``/forget`` removes the row from
        every query while the text stays readable in the file — which is the difference
        between a delete and a delete that looks like one.

        ``TRUNCATE`` rather than the default ``PASSIVE``: PASSIVE merely lets the log be
        reused, and the point here is to remove its contents. Runs after the write lock
        is released; a checkpoint cannot proceed while this connection holds it.

        Best-effort by design: a busy database returns instead of raising, and failing a
        user's delete because a checkpoint could not run immediately would be worse than
        leaving the log for the next one. Serialised by ``_checkpoint_lock`` so two
        concurrent deletes cannot reset the WAL from two connections at once.
        """
        async with self._checkpoint_lock:
            await self._run_checkpoint()

    async def _run_checkpoint(self) -> None:
        """The PRAGMA itself; split out so the serialisation can be tested.

        ``AsyncEngine.begin`` is a read-only attribute, so a test cannot substitute the
        connection. This indirection gives the test one seam that records overlap
        without touching SQLAlchemy internals.
        """
        try:
            async with self.engine.begin() as conn:
                result = await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
                # The PRAGMA returns (busy, log, checkpointed). A busy result is not an
                # exception, so it used to pass silently and a delete could report
                # success while its bytes stayed in the WAL. Best-effort still returns,
                # but the operator's log says the truncation did not happen.
                row = result.first() if result is not None else None
                values = tuple(row) if row is not None else ()
                if values and int(values[0] or 0) != 0:
                    logger.warning(
                        "wal checkpoint incomplete busy=%s log=%s checkpointed=%s",
                        values[0],
                        values[1] if len(values) > 1 else "?",
                        values[2] if len(values) > 2 else "?",
                    )
        except Exception:
            logger.warning("wal checkpoint skipped", exc_info=True)

    async def close(self) -> None:
        await self.engine.dispose()


_db: Database | None = None


async def get_database(url: str | None = None) -> Database:
    global _db
    if _db is None:
        from soapbot.config import settings

        _db = Database(url or settings.resolved_db_url)
        await _db.init()
    return _db


def current_database() -> Database | None:
    """The already-initialised database, or ``None``. Never creates one.

    ``get_database()`` builds the schema on first use, which is the wrong side effect
    for a readiness probe: a probe must observe whether the database works, not be the
    thing that creates it. Returning ``None`` before startup has run also lets the
    caller distinguish "not ready yet" from "broken".
    """
    return _db


async def reset_database() -> None:
    """Test helper: drop the singleton so a fresh temp DB can be created."""
    global _db
    if _db is not None:
        await _db.close()
    _db = None


def vector_to_blob(vec: list[float]) -> bytes:
    import numpy as np

    return np.asarray(vec, dtype=np.float32).tobytes()


def blob_to_vector(blob: bytes | None, dim: int = 0) -> list[float]:
    if not blob:
        return []
    import numpy as np

    return np.frombuffer(blob, dtype=np.float32).tolist()


def row_to_dict(row: Any) -> dict[str, Any]:
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}

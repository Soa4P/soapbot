"""A deleted memory must not stay readable in the database files.

SQLite keeps two copies of a deleted row that the query layer no longer shows:

* free pages inside the ``.db`` file, unless ``secure_delete`` is on — and the CPython
  build of SQLite does not enable ``SQLITE_SECURE_DELETE``, so the default is off;
* the write-ahead log, until something checkpoints it.

For a companion app the deleted row is the user's own text, so "gone from every query"
is not the property that matters; "gone from the files" is. These tests write a unique
sentinel, delete it through the public store API, and look for the bytes.

The assertion is deliberately a byte search rather than a query: a query proves the
row is invisible to SQL, which was already true before this change.
"""

from __future__ import annotations

import uuid
from contextlib import closing
from pathlib import Path

import pytest

from soapbot.memory.db import Database
from soapbot.memory.store import KnowledgeBase, MemoryStore


def _files(directory: Path) -> list[Path]:
    return [p for p in directory.glob("*") if p.suffix in {".db", ".db-wal", ".db-shm"}]


def _contains(directory: Path, needle: bytes) -> list[str]:
    found: list[str] = []
    for path in _files(directory):
        if needle in path.read_bytes():
            found.append(path.name)
    return found


@pytest.fixture
async def database(tmp_path: Path):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'mem.db'}")
    await db.init()
    try:
        yield db, tmp_path
    finally:
        await db.close()


async def test_a_forgotten_memory_is_not_left_in_the_database_files(database) -> None:
    db, directory = database
    store = MemoryStore(db, embedder=None)
    sentinel = f"SENTINEL-{uuid.uuid4().hex}"

    memory_id = await store.add_memory(content=f"remember {sentinel}", embed=False)
    assert _contains(directory, sentinel.encode()), "the fixture must write the sentinel first"

    assert await store.delete_memory(memory_id) is True

    remaining = _contains(directory, sentinel.encode())
    assert remaining == [], f"deleted text is still present in {remaining}"


async def test_replacing_a_knowledge_document_does_not_keep_the_old_chunks(database) -> None:
    """Re-importing a document deletes the previous chunks; they must not linger."""
    db, directory = database
    kb = KnowledgeBase(db, embedder=None)
    sentinel = f"SENTINEL-{uuid.uuid4().hex}"

    await kb.add_document("faq", "FAQ", f"old answer {sentinel}")
    assert _contains(directory, sentinel.encode()), "the fixture must write the sentinel first"

    removed = await kb.delete_document("faq")

    assert removed > 0
    remaining = _contains(directory, sentinel.encode())
    assert remaining == [], f"deleted chunk text is still present in {remaining}"


def test_fts5_tables_enable_table_level_secure_delete(database) -> None:
    """Core PRAGMA secure_delete=ON is separate from FTS5's per-table option."""
    import sqlite3

    _db, directory = database
    # `with sqlite3.connect(...)` commits but does NOT close the connection; closing()
    # closes it, so the handle does not sit open until garbage collection.
    with closing(sqlite3.connect(directory / "mem.db")) as conn:
        for name in ("messages_fts", "memories_fts", "knowledge_fts"):
            if name == "messages_fts":
                rows = conn.execute(
                    "SELECT v FROM messages_fts_config WHERE k = ?",
                    ("secure-delete",),
                ).fetchall()
            elif name == "memories_fts":
                rows = conn.execute(
                    "SELECT v FROM memories_fts_config WHERE k = ?",
                    ("secure-delete",),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT v FROM knowledge_fts_config WHERE k = ?",
                    ("secure-delete",),
                ).fetchall()
            assert rows and int(rows[0][0]) == 1, (name, rows)

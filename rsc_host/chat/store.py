"""Chats on the robot: SQLite, one connection, on one worker thread.

``sqlite3`` blocks, and on an SD card a commit can take tens to hundreds of
milliseconds. Run on the event loop that would stall flipper ramps, the capture
chain and the keepalive pings (REVIEW-2 CH5). So every call goes through a
single-thread executor that owns the one connection, and the loop only awaits.

Settings (S3-33): WAL with ``synchronous=NORMAL`` (a power cut can lose the
last second but doesn't corrupt), ``foreign_keys=ON`` (without it SQLite
ignores ``ON DELETE CASCADE``, REVIEW-2 CH4), ``secure_delete=ON`` (deleted
text is overwritten, C9). ``PRAGMA quick_check`` at start; a damaged file is
renamed ``chats.db.damaged-startup-<startup_count>`` and a new one started, as
:class:`~rsc_host.state.StateStore` treats a damaged file as absent.

Schema (S3-35): ``DESIGN.md`` §4.1 without ``files`` (step 4 adds it), with
``streaming`` as a status, ``reason`` and ``truncated`` on messages, an index on
``messages(conversation_id, id)`` and ``user_version = 1``. Answers left
``streaming`` by a crash or power cut are marked ``stopped``, reason
``restart``, at start.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

DB_NAME = "chats.db"
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    user_id    TEXT NOT NULL DEFAULT 'default'
);
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_id         TEXT NOT NULL,
    role            TEXT NOT NULL,              -- 'user' | 'assistant'
    text            TEXT NOT NULL,
    source          TEXT NOT NULL,              -- 'console' | 'voice' | 'routine'
    status          TEXT NOT NULL,              -- 'done' | 'streaming' | 'stopped' | 'failed'
    reason          TEXT,
    truncated       INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages(conversation_id, id);
"""

_MESSAGE_COLUMNS = "id, turn_id, role, text, status, source, created_at, truncated, reason"


class StorageFullError(Exception):
    """SQLite said the database or disk is full."""


@dataclass(frozen=True)
class Turn:
    """A finished earlier turn, as the history window sees it."""

    question: str
    answer: str


def _message(row: tuple[Any, ...]) -> dict[str, Any]:
    mid, turn_id, role, text, status, source, created_at, truncated, reason = row
    return {
        "id": mid, "turn_id": turn_id, "role": role, "text": text,
        "status": status, "source": source, "created_at": created_at,
        "truncated": bool(truncated), "reason": reason,
    }


class ChatStore:
    """``chats.db`` in ``directory``. Every method is a coroutine that runs its
    SQL on the store's one thread.

    ``slow_s`` delays every call on that thread; tests use it to stand in for a
    slow SD card and show the event loop isn't held up.
    """

    def __init__(self, directory: Path, startup_count: int | None) -> None:
        self.path = Path(directory) / DB_NAME
        self._startup_count = startup_count
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-store")
        self._conn: sqlite3.Connection | None = None
        self.slow_s = 0.0
        self.renamed_to: Path | None = None
        self.stopped_at_start = 0

    # ---- plumbing ----

    async def _call(self, fn: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._run, fn, args)

    def _run(self, fn: Callable[..., T], args: tuple[Any, ...]) -> T:
        if self.slow_s:
            time.sleep(self.slow_s)
        try:
            return fn(*args)
        except sqlite3.OperationalError as exc:
            if "full" in str(exc).lower():
                raise StorageFullError(str(exc)) from exc
            raise

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("chat store is not open")
        return self._conn

    # ---- open and close ----

    async def open(self) -> None:
        await self._call(self._open)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA secure_delete=ON")
        return conn

    def _healthy(self, conn: sqlite3.Connection) -> bool:
        rows = conn.execute("PRAGMA quick_check").fetchall()
        return [r[0] for r in rows] == ["ok"]

    def _open(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = self._connect()
            healthy = self._healthy(conn)
        except sqlite3.DatabaseError as exc:
            log.warning("chat database %s unreadable: %s", self.path, exc)
            healthy = False
        if not healthy:
            if conn is not None:
                conn.close()
            self._set_aside()
            conn = self._connect()
        assert conn is not None
        conn.executescript(_SCHEMA)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            log.warning("chat database is version %d, this code knows %d", version, SCHEMA_VERSION)
        cur = conn.execute(
            "UPDATE messages SET status='stopped', reason='restart' WHERE status='streaming'"
        )
        self.stopped_at_start = cur.rowcount
        conn.commit()
        if self.stopped_at_start:
            log.info("marked %d half-written answer(s) stopped (restart)", self.stopped_at_start)
        self._conn = conn

    def _set_aside(self) -> None:
        """Rename a damaged database (and its WAL) out of the way."""
        count = self._startup_count if self._startup_count is not None else 0
        base = self.path.with_name(f"{DB_NAME}.damaged-startup-{count:04d}")
        target, n = base, 1
        while target.exists():
            n += 1
            target = base.with_name(f"{base.name}-{n}")
        for suffix in ("-wal", "-shm"):
            side = self.path.with_name(self.path.name + suffix)
            if side.exists():
                side.rename(target.with_name(target.name + suffix))
        if self.path.exists():
            self.path.rename(target)
        self.renamed_to = target
        log.warning("chat database was damaged; moved to %s and started a new one", target)

    async def close(self) -> None:
        if self._conn is not None:
            try:
                await self._call(self._close)
            except Exception:
                log.exception("closing the chat database failed")
        self._executor.shutdown(wait=True)

    def _close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ---- writes ----

    async def add_question(
        self,
        chat_id: str,
        new_title: str | None,
        turn_id: str,
        text: str,
        source: str,
        now: float,
    ) -> str | None:
        """Save a question in one transaction, creating the chat first when
        ``new_title`` is given. Returns the chat's title, or None (and saves
        nothing) when an existing chat was named that doesn't exist."""
        def _do() -> str | None:
            conn = self.conn
            try:
                if new_title is not None:
                    conn.execute(
                        "INSERT INTO conversations (id, title, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?)",
                        (chat_id, new_title, now, now),
                    )
                    title = new_title
                else:
                    row = conn.execute(
                        "SELECT title FROM conversations WHERE id=?", (chat_id,)
                    ).fetchone()
                    if row is None:
                        return None
                    title = str(row[0])
                conn.execute(
                    "INSERT INTO messages (conversation_id, turn_id, role, text, source,"
                    " status, created_at) VALUES (?, ?, 'user', ?, ?, 'done', ?)",
                    (chat_id, turn_id, text, source, now),
                )
                conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, chat_id))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return title
        return await self._call(_do)

    async def create_chat(self, chat_id: str, title: str, now: float) -> None:
        def _do() -> None:
            self.conn.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (chat_id, title, now, now),
            )
            self.conn.commit()
        await self._call(_do)

    async def add_message(
        self,
        chat_id: str,
        turn_id: str,
        role: str,
        text: str,
        source: str,
        status: str,
        now: float,
        *,
        reason: str | None = None,
        truncated: bool = False,
    ) -> int:
        def _do() -> int:
            cur = self.conn.execute(
                "INSERT INTO messages (conversation_id, turn_id, role, text, source, status,"
                " reason, truncated, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, turn_id, role, text, source, status, reason, int(truncated), now),
            )
            self.conn.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?", (now, chat_id)
            )
            self.conn.commit()
            return int(cur.lastrowid or 0)
        return await self._call(_do)

    async def set_text(self, message_id: int, text: str) -> None:
        """Save a streaming answer's text so far (once per delta)."""
        def _do() -> None:
            self.conn.execute("UPDATE messages SET text=? WHERE id=?", (text, message_id))
            self.conn.commit()
        await self._call(_do)

    async def finish(
        self,
        message_id: int,
        chat_id: str,
        text: str,
        status: str,
        reason: str | None,
        truncated: bool,
        now: float,
    ) -> None:
        def _do() -> None:
            self.conn.execute(
                "UPDATE messages SET text=?, status=?, reason=?, truncated=? WHERE id=?",
                (text, status, reason, int(truncated), message_id),
            )
            self.conn.execute(
                "UPDATE conversations SET updated_at=? WHERE id=?", (now, chat_id)
            )
            self.conn.commit()
        await self._call(_do)

    async def delete_chat(self, chat_id: str) -> bool:
        def _do() -> bool:
            cur = self.conn.execute("DELETE FROM conversations WHERE id=?", (chat_id,))
            self.conn.commit()
            # Old page images holding the text live on in the WAL until it is
            # checkpointed; truncate it so a delete is a delete on disk too.
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return cur.rowcount > 0
        return await self._call(_do)

    async def delete_all(self) -> int:
        def _do() -> int:
            count = self.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            # Every table by name, not only through the cascade (REVIEW-2 CH4).
            self.conn.execute("DELETE FROM messages")
            self.conn.execute("DELETE FROM conversations")
            self.conn.commit()
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return int(count)
        return await self._call(_do)

    # ---- reads ----

    async def chat_title(self, chat_id: str) -> str | None:
        def _do() -> str | None:
            row = self.conn.execute(
                "SELECT title FROM conversations WHERE id=?", (chat_id,)
            ).fetchone()
            return None if row is None else str(row[0])
        return await self._call(_do)

    async def list_chats(self, limit: int) -> list[dict[str, Any]]:
        def _do() -> list[dict[str, Any]]:
            rows = self.conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at, COUNT(m.id),"
                " COALESCE(MAX(m.id), 0) AS last_id"
                " FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id"
                " GROUP BY c.id ORDER BY last_id DESC, c.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {"id": r[0], "title": r[1], "created_at": r[2], "last_at": r[3], "messages": r[4]}
                for r in rows
            ]
        return await self._call(_do)

    async def get_chat(
        self, chat_id: str, before: int | None, limit: int
    ) -> dict[str, Any] | None:
        def _do() -> dict[str, Any] | None:
            row = self.conn.execute(
                "SELECT title FROM conversations WHERE id=?", (chat_id,)
            ).fetchone()
            if row is None:
                return None
            if before is None:
                rows = self.conn.execute(
                    f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE conversation_id=?"
                    " ORDER BY id DESC LIMIT ?",
                    (chat_id, limit + 1),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE conversation_id=? AND id<?"
                    " ORDER BY id DESC LIMIT ?",
                    (chat_id, before, limit + 1),
                ).fetchall()
            more = len(rows) > limit
            messages = [_message(r) for r in reversed(rows[:limit])]
            return {"title": row[0], "messages": messages, "more": more}
        return await self._call(_do)

    async def finished_turns(self, chat_id: str) -> list[Turn]:
        """Every finished turn of the chat, oldest first (S3-26): answered
        ``done``, or ``stopped`` with some text (a capped answer is ``done``)."""
        def _do() -> list[Turn]:
            rows = self.conn.execute(
                "SELECT turn_id, role, text, status FROM messages"
                " WHERE conversation_id=? ORDER BY id",
                (chat_id,),
            ).fetchall()
            questions: dict[str, str] = {}
            turns: list[Turn] = []
            for turn_id, role, text, status in rows:
                if role == "user":
                    questions[turn_id] = text
                elif (
                    role == "assistant"
                    and turn_id in questions
                    and status in ("done", "stopped")
                    and text
                ):
                    turns.append(Turn(questions.pop(turn_id), text))
            return turns
        return await self._call(_do)

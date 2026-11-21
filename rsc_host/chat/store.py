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

Schema (S3-35): ``DESIGN.md`` §4.1, with ``streaming`` as a status, ``reason``
and ``truncated`` on messages, and an index on ``messages(conversation_id, id)``.
Answers left ``streaming`` by a crash or power cut are marked ``stopped``,
reason ``restart``, at start.

**Files (step 4, ``user_version = 2``).** ``plans/step-4-files.md`` §1.1, plus
``position``, ``chars``, ``read_chars`` and ``deleted`` (Kevin, 21 Nov), so
listing, paging and the pin line never read ``data``. ``data`` is the last
column: SQLite then reads a row's other columns without touching the pages
that hold the file. A version 1 database gains the table at start; nothing
else changes. A file is *unsent* while ``message_id`` is NULL. Deleting a sent
file clears ``data`` and keeps its name and size; deleting an unsent one
removes the row.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from rsc_host.chat.files import PinnedFile, head_bytes, head_text, share
from rsc_host.errors import BadFileError

log = logging.getLogger(__name__)

T = TypeVar("T")

DB_NAME = "chats.db"
SCHEMA_VERSION = 2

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
CREATE TABLE IF NOT EXISTS files (
    id              TEXT PRIMARY KEY,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE CASCADE,  -- NULL until sent
    message_id      INTEGER REFERENCES messages(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL DEFAULT 0,     -- place in chat.send's file_ids
    name            TEXT NOT NULL,
    mime            TEXT NOT NULL,
    size            INTEGER NOT NULL,
    readable        INTEGER NOT NULL,               -- FA3
    chars           INTEGER NOT NULL DEFAULT 0,     -- characters, when readable
    read_chars      INTEGER NOT NULL DEFAULT 0,     -- what the model reads, set at send
    deleted         INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    data            BLOB NOT NULL                   -- last: see the module docstring
);
CREATE INDEX IF NOT EXISTS files_by_message ON files(message_id);
"""

_MESSAGE_COLUMNS = "id, turn_id, role, text, status, source, created_at, truncated, reason"
_FILE_COLUMNS = "id, name, mime, size, readable, read_chars, deleted"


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


def _file(row: tuple[Any, ...]) -> dict[str, Any]:
    fid, name, mime, size, readable, read_chars, deleted = row
    return {
        "id": fid, "name": name, "mime": mime, "size": size,
        "readable": bool(readable), "read_chars": read_chars, "deleted": bool(deleted),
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
        if version in (0, 1):  # new, or step 3's: the script above added files
            if version == 1:
                log.info("chat database moved from version 1 to %d (files)", SCHEMA_VERSION)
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
        file_ids: Sequence[str] = (),
    ) -> tuple[str, list[dict[str, Any]]] | None:
        """Save a question in one transaction, creating the chat first when
        ``new_title`` is given, and attach ``file_ids`` to it. Returns the
        chat's title and the attached files, or None (and saves nothing) when
        an existing chat was named that doesn't exist. Raises
        :class:`BadFileError` (and saves nothing) for an unknown, already sent
        or repeated file."""
        def _do() -> tuple[str, list[dict[str, Any]]] | None:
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
                chars = self._unsent_chars(file_ids)
                cur = conn.execute(
                    "INSERT INTO messages (conversation_id, turn_id, role, text, source,"
                    " status, created_at) VALUES (?, ?, 'user', ?, ?, 'done', ?)",
                    (chat_id, turn_id, text, source, now),
                )
                message_id = cur.lastrowid
                shares = zip(file_ids, share(chars), strict=True)
                for position, (file_id, read) in enumerate(shares):
                    conn.execute(
                        "UPDATE files SET conversation_id=?, message_id=?, position=?,"
                        " read_chars=? WHERE id=?",
                        (chat_id, message_id, position, read, file_id),
                    )
                conn.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, chat_id))
                conn.commit()
                files = [
                    _file(r) for r in conn.execute(
                        f"SELECT {_FILE_COLUMNS} FROM files WHERE message_id=? ORDER BY position",
                        (message_id,),
                    )
                ]
            except BaseException:
                conn.rollback()
                raise
            return title, files
        return await self._call(_do)

    def _unsent_chars(self, file_ids: Sequence[str]) -> list[int]:
        """Each named file's readable characters (0 when not readable), or
        :class:`BadFileError` when one isn't an unsent file."""
        if len(set(file_ids)) != len(file_ids):
            raise BadFileError("a file is named twice")
        chars: list[int] = []
        for file_id in file_ids:
            row = self.conn.execute(
                "SELECT readable, chars, message_id FROM files WHERE id=?", (file_id,)
            ).fetchone()
            if row is None:
                raise BadFileError(f"unknown file: {file_id}")
            if row[2] is not None:
                raise BadFileError(f"file already sent: {file_id}")
            chars.append(int(row[1]) if row[0] else 0)
        return chars

    async def add_file(
        self,
        file_id: str,
        name: str,
        mime: str,
        data: bytes,
        readable: bool,
        chars: int,
        now: float,
    ) -> None:
        """Store an uploaded file, not yet sent."""
        def _do() -> None:
            self.conn.execute(
                "INSERT INTO files (id, name, mime, size, readable, chars, created_at, data)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (file_id, name, mime, len(data), int(readable), chars, now, data),
            )
            self.conn.commit()
        await self._call(_do)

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
            # Unsent files belong to no chat: they stay until sent or expired.
            self.conn.execute("DELETE FROM files WHERE message_id IS NOT NULL")
            self.conn.execute("DELETE FROM messages")
            self.conn.execute("DELETE FROM conversations")
            self.conn.commit()
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return int(count)
        return await self._call(_do)

    async def delete_file(self, file_id: str) -> dict[str, Any] | None:
        """``chat.file.delete``: clear a sent file's data (keeping its name and
        size), or remove an unsent file's row. None for an unknown file;
        ``changed`` is false when it was already deleted."""
        def _do() -> dict[str, Any] | None:
            row = self.conn.execute(
                "SELECT conversation_id, message_id, deleted FROM files WHERE id=?", (file_id,)
            ).fetchone()
            if row is None:
                return None
            conversation_id, message_id, deleted = row
            out = {"conversation_id": conversation_id, "message_id": message_id,
                   "changed": not deleted}
            if deleted:
                return out
            if message_id is None:
                self.conn.execute("DELETE FROM files WHERE id=?", (file_id,))
            else:
                self.conn.execute(
                    "UPDATE files SET data=zeroblob(0), deleted=1 WHERE id=?", (file_id,)
                )
            self.conn.commit()
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return out
        return await self._call(_do)

    async def delete_unsent(self, file_id: str | None = None) -> int:
        """Remove unsent files: one (if still unsent) or, at start, all."""
        def _do() -> int:
            if file_id is None:
                cur = self.conn.execute("DELETE FROM files WHERE message_id IS NULL")
            else:
                cur = self.conn.execute(
                    "DELETE FROM files WHERE id=? AND message_id IS NULL", (file_id,)
                )
            self.conn.commit()
            if cur.rowcount:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return int(cur.rowcount)
        return await self._call(_do)

    # ---- reads ----

    async def file_meta(self, file_id: str) -> dict[str, Any] | None:
        """A file's row without its data, plus its ``rowid`` for reading."""
        def _do() -> dict[str, Any] | None:
            row = self.conn.execute(
                f"SELECT rowid, {_FILE_COLUMNS} FROM files WHERE id=?", (file_id,)
            ).fetchone()
            if row is None:
                return None
            return {"rowid": row[0], **_file(row[1:])}
        return await self._call(_do)

    async def read_file(self, rowid: int, offset: int, size: int) -> bytes:
        """Up to ``size`` bytes of a file's data from ``offset`` (b"" past its end)."""
        def _do() -> bytes:
            with self.conn.blobopen("files", "data", rowid, readonly=True) as blob:
                if offset >= len(blob):
                    return b""
                blob.seek(offset)
                return blob.read(size)
        return await self._call(_do)

    async def pinned(self, chat_id: str, *, with_text: bool) -> list[PinnedFile]:
        """FA2a: the readable, undeleted files of the chat's newest question
        that has any, in their order; with their text when ``with_text``."""
        def _do() -> list[PinnedFile]:
            where = "readable=1 AND deleted=0 AND read_chars>0"
            row = self.conn.execute(
                f"SELECT MAX(message_id) FROM files WHERE conversation_id=? AND {where}",
                (chat_id,),
            ).fetchone()
            if row is None or row[0] is None:
                return []
            out = []
            for rowid, fid, name, chars, read_chars in self.conn.execute(
                f"SELECT rowid, id, name, chars, read_chars FROM files"
                f" WHERE message_id=? AND {where} ORDER BY position",
                (row[0],),
            ).fetchall():
                text = ""
                if with_text:
                    with self.conn.blobopen("files", "data", rowid, readonly=True) as blob:
                        text = head_text(blob.read(head_bytes(read_chars)), read_chars)
                out.append(PinnedFile(fid, name, chars, read_chars, text))
            return out
        return await self._call(_do)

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
            self._attach_files(messages)
            return {"title": row[0], "messages": messages, "more": more}
        return await self._call(_do)

    def _attach_files(self, messages: list[dict[str, Any]]) -> None:
        """Give every message its ``files`` (none for answers), without data."""
        by_message: dict[int, list[dict[str, Any]]] = {m["id"]: [] for m in messages}
        ids = [m["id"] for m in messages if m["role"] == "user"]
        if ids:
            marks = ",".join("?" * len(ids))
            for r in self.conn.execute(
                f"SELECT message_id, {_FILE_COLUMNS} FROM files WHERE message_id IN ({marks})"
                " ORDER BY message_id, position",
                ids,
            ):
                by_message[r[0]].append(_file(r[1:]))
        for m in messages:
            m["files"] = by_message[m["id"]]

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

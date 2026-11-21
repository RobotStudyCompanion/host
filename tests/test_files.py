"""Files in chats and the export (step 4).

``plans/step-4-files.md`` §2.5 lists what these cover. The two connections run
on a real :class:`~rsc_host.server.Server` on a free port, with the chat rig
(:mod:`tests.chat_rig`) and the fake Ollama behind them.
"""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import websockets

from rsc_host.auth import TokenAuth
from rsc_host.chat import files as chat_files
from rsc_host.chat.files import (
    MAX_FILE_BYTES,
    PinnedFile,
    examine,
    head_bytes,
    head_text,
    pin_message,
    share,
)
from rsc_host.chat.history import MAX_TOKENS, history_room, window
from rsc_host.chat.store import ChatStore, Turn
from rsc_host.file_endpoints import build_file_download_handler, build_file_upload_handler
from rsc_host.motion import MotionOwners
from rsc_host.protocol import ErrorCode
from rsc_host.server import Server
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama

TOKEN = "files-test-token"
REPORT = Path(__file__).resolve().parent.parent / "scripts" / "timing_report.py"
MIB = 1024 * 1024
FRAME = 512 * 1024  # under the server's 1 MiB message cap

NOTES = ("Photosynthesis turns light into sugar. " * 300)[:9200]  # 9,200 characters
PIN_HEAD = "The student shared notes.md (first 1,500 of 9,200 characters):\n"


# ---- rigs ----


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake) -> AsyncIterator[Rig]:
    r = await Rig(tmp_path, fake).start()
    yield r
    await r.stop()


Serve = Callable[..., Awaitable[int]]


@pytest.fixture
async def serve(rig) -> AsyncIterator[Serve]:
    """``await serve(**upload_kwargs)`` starts a server and returns its port."""
    servers: list[Server] = []

    async def _serve(get_chat: Callable[[], Any] | None = None, **upload_kwargs: Any) -> int:
        chat = get_chat or (lambda: rig.chat)
        server = Server(
            rig.dispatcher, rig.bus, TokenAuth(TOKEN), motion=MotionOwners(),
            bind="127.0.0.1", port=0,
        )
        server.add_path_handler("/files/upload", build_file_upload_handler(chat, **upload_kwargs))
        server.add_path_handler(
            "/files/download",
            build_file_download_handler(chat, robot_name="testbot", host_version="9.9.9"),
        )
        await server.start()
        servers.append(server)
        return int(server._server.sockets[0].getsockname()[1])  # type: ignore[union-attr]

    yield _serve
    for server in servers:
        await server.stop()


@pytest.fixture
async def port(serve) -> int:
    return await serve()


def _connect(port: int, path: str) -> Any:
    return websockets.connect(
        f"ws://127.0.0.1:{port}{path}", subprotocols=["bearer", TOKEN],  # type: ignore[list-item]
    )


async def upload(
    port: int, name: str, data: bytes, mime: str = "text/plain", size: int | None = None
) -> dict[str, Any]:
    async with _connect(port, "/files/upload") as ws:
        await ws.send(json.dumps({"name": name, "mime": mime,
                                  "size": len(data) if size is None else size}))
        try:
            for i in range(0, len(data), FRAME):
                await ws.send(data[i:i + FRAME])
        except websockets.ConnectionClosed:
            pass  # refused from the header while the data was still going out
        return json.loads(await ws.recv())


async def uploaded(port: int, name: str, data: bytes | str, mime: str = "text/plain") -> str:
    raw = data.encode() if isinstance(data, str) else data
    reply = await upload(port, name, raw, mime)
    assert reply["ok"] is True, reply
    return str(reply["file"]["id"])


async def download(port: int, request: dict[str, Any]) -> tuple[dict[str, Any], bytes, list[int]]:
    """The answer, the bytes, and each binary frame's size."""
    async with _connect(port, "/files/download") as ws:
        await ws.send(json.dumps(request))
        header = json.loads(await ws.recv())
        body, frames = bytearray(), []
        if header.get("ok"):
            async for frame in ws:
                assert isinstance(frame, bytes)
                frames.append(len(frame))
                body += frame
        return header, bytes(body), frames


async def sql(rig: Rig, query: str, *params: Any) -> list[tuple[Any, ...]]:
    """Read ``chats.db`` on the store's own thread."""
    store = rig.chat.store
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        store._executor, lambda: store.conn.execute(query, params).fetchall()
    )


async def ask(rig: Rig, text: str = "What does it say?", **args: Any) -> dict[str, Any]:
    result = await rig.send(text, **args)
    await rig.done(result["turn_id"])
    return result


def prompts(fake: FakeOllama) -> list[list[dict[str, str]]]:
    return [r["messages"] for r in fake.chat_requests()]


# ---- the rules ----


class TestRules:
    def test_readable_by_name_and_utf8(self) -> None:
        assert examine("notes.md", b"hi") == (True, 2)
        assert examine("NOTES.TXT", b"hi") == (True, 2)       # without case
        assert examine("notes.txt", b"\xef\xbb\xbfhi") == (True, 2)  # BOM dropped
        assert examine("notes.txt", b"\xff\xfe bad") == (False, 0)   # not UTF-8
        assert examine("photo.png", b"hi") == (False, 0)
        assert examine("notes.md.pdf", b"hi") == (False, 0)

    def test_share_in_order(self) -> None:
        assert share([1000, 900]) == [1000, 500]
        assert share([0, 2000, 10]) == [0, 1500, 0]
        assert share([10, 20]) == [10, 20]

    def test_head_text_cuts_whole_characters(self) -> None:
        emoji = ("😀" * 2000).encode()  # 4 bytes each: the cut lands inside one
        assert head_text(emoji[:head_bytes(1500)], 1500) == "😀" * 1500
        with_bom = b"\xef\xbb\xbf" + "é".encode() * 10
        assert head_text(with_bom[:head_bytes(3)], 3) == "ééé"

    def test_pin_message(self) -> None:
        whole = PinnedFile("a", "a.md", 900, 900, "x" * 900)
        cut = PinnedFile("b", "b.txt", 9200, 600, "y" * 600)
        text = pin_message([whole, cut])
        assert text == (
            "The student shared a.md:\n" + "x" * 900 + "\n\n"
            "The student shared b.txt (first 600 of 9,200 characters):\n" + "y" * 600
        )
        assert pin_message([]) is None

    def test_history_room_shrinks_by_the_pin(self) -> None:
        pin = "p" * 1500
        assert history_room(None) == MAX_TOKENS
        assert history_room(pin) == MAX_TOKENS - 500
        turns = [Turn("q" * 33, "a" * 270)] * 3  # 101 tokens each
        assert len(window(turns)) == 3
        # 303 tokens don't fit in 300: the oldest half (two turns) goes.
        assert len(window(turns, history_room(pin))) == 1


# ---- storage ----

_V1_SCHEMA = """
CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, user_id TEXT NOT NULL DEFAULT 'default');
CREATE TABLE messages (id INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, reason TEXT, truncated INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL);
CREATE INDEX messages_by_conversation ON messages(conversation_id, id);
INSERT INTO conversations VALUES ('c1', 'Old chat', 1, 2, 'default');
INSERT INTO messages (conversation_id, turn_id, role, text, source, status, created_at)
    VALUES ('c1', 't1', 'user', 'Old question', 'console', 'done', 1);
PRAGMA user_version = 1;
"""


class TestStorage:
    async def test_version_1_gains_the_table(self, tmp_path) -> None:
        conn = sqlite3.connect(tmp_path / "chats.db")
        conn.executescript(_V1_SCHEMA)
        conn.close()
        store = ChatStore(tmp_path, 3)
        await store.open()
        try:
            page = await store.get_chat("c1", None, 50)
            assert page is not None and page["title"] == "Old chat"
            assert [m["text"] for m in page["messages"]] == ["Old question"]
            assert page["messages"][0]["files"] == []
            loop = asyncio.get_running_loop()
            version, tables = await loop.run_in_executor(store._executor, lambda: (
                store.conn.execute("PRAGMA user_version").fetchone()[0],
                {r[0] for r in store.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")},
            ))
            assert version == 2 and "files" in tables
        finally:
            await store.close()

    async def test_deleting_a_chat_removes_its_files(self, rig, port) -> None:
        keep = await uploaded(port, "keep.md", "kept")
        drop = await uploaded(port, "drop.md", "dropped")
        kept_chat = (await ask(rig, file_ids=[keep]))["conversation_id"]
        dropped_chat = (await ask(rig, file_ids=[drop]))["conversation_id"]
        await rig.ok("chat.delete", id=dropped_chat)
        assert await sql(rig, "SELECT id FROM files") == [(keep,)]
        await rig.ok("chat.delete_all", confirm=True)
        assert await sql(rig, "SELECT id FROM files") == []
        assert kept_chat

    async def test_delete_all_keeps_unsent_files(self, rig, port) -> None:
        unsent = await uploaded(port, "draft.md", "draft")
        await rig.ok("chat.delete_all", confirm=True)
        assert await sql(rig, "SELECT id FROM files") == [(unsent,)]


# ---- /files/upload ----


class TestUpload:
    async def test_exactly_20_mb_works(self, rig, port) -> None:
        reply = await upload(port, "big.bin", bytes(MAX_FILE_BYTES), "application/x")
        assert reply["ok"] is True
        assert reply["file"]["size"] == MAX_FILE_BYTES and reply["file"]["readable"] is False
        assert await sql(rig, "SELECT size, length(data) FROM files") == [
            (MAX_FILE_BYTES, MAX_FILE_BYTES)
        ]

    async def test_reply_shape(self, port) -> None:
        reply = await upload(port, "notes.md", NOTES.encode(), "text/markdown")
        file = reply["file"]
        assert set(file) == {"id", "name", "mime", "size", "readable"}
        assert len(file["id"]) == 32
        assert (file["name"], file["mime"], file["size"], file["readable"]) == (
            "notes.md", "text/markdown", 9200, True
        )

    async def test_empty_mime_and_empty_file(self, rig, port) -> None:
        reply = await upload(port, "empty.txt", b"", mime="")
        assert reply["ok"] is True
        assert reply["file"]["mime"] == "application/octet-stream"
        assert reply["file"]["size"] == 0 and reply["file"]["readable"] is True

    async def test_one_byte_over_is_refused_before_data(self, rig, port) -> None:
        async with _connect(port, "/files/upload") as ws:
            await ws.send(json.dumps({"name": "big.bin", "mime": "x",
                                      "size": MAX_FILE_BYTES + 1}))
            reply = json.loads(await ws.recv())  # no data was sent
        assert reply["ok"] is False and reply["error"]["code"] == "too_large"
        assert "20 MB" in reply["error"]["message"]
        assert await sql(rig, "SELECT COUNT(*) FROM files") == [(0,)]

    async def test_early_close_stores_nothing(self, rig, port) -> None:
        async with _connect(port, "/files/upload") as ws:
            await ws.send(json.dumps({"name": "a.txt", "mime": "text/plain", "size": 10}))
            await ws.send(b"12345")
        await asyncio.sleep(0.1)
        assert await sql(rig, "SELECT COUNT(*) FROM files") == [(0,)]

    async def test_more_than_the_size_is_refused(self, rig, port) -> None:
        reply = await upload(port, "a.txt", b"123456", size=5)
        assert reply["error"]["code"] == "size_mismatch"
        assert await sql(rig, "SELECT COUNT(*) FROM files") == [(0,)]

    async def test_text_frame_inside_the_data(self, port) -> None:
        async with _connect(port, "/files/upload") as ws:
            await ws.send(json.dumps({"name": "a.txt", "mime": "text/plain", "size": 4}))
            await ws.send(b"ab")
            await ws.send("cd")
            assert json.loads(await ws.recv())["error"]["code"] == "bad_header"

    @pytest.mark.parametrize("header", [
        b"binary first",
        "not json",
        json.dumps([1, 2]),
        json.dumps({"mime": "text/plain", "size": 1}),
        json.dumps({"name": "", "mime": "text/plain", "size": 1}),
        json.dumps({"name": "a/b.txt", "mime": "text/plain", "size": 1}),
        json.dumps({"name": "a\\b.txt", "mime": "text/plain", "size": 1}),
        json.dumps({"name": "a\nb.txt", "mime": "text/plain", "size": 1}),
        json.dumps({"name": "..", "mime": "text/plain", "size": 1}),
        json.dumps({"name": "x" * 256, "mime": "text/plain", "size": 1}),
        json.dumps({"name": "a.txt", "mime": "m" * 256, "size": 1}),
        json.dumps({"name": "a.txt", "mime": "text/plain", "size": -1}),
        json.dumps({"name": "a.txt", "mime": "text/plain", "size": True}),
        json.dumps({"name": "a.txt", "mime": "text/plain", "size": 1.5}),
    ])
    async def test_bad_header(self, port, header) -> None:
        async with _connect(port, "/files/upload") as ws:
            await ws.send(header)
            reply = json.loads(await ws.recv())
        assert reply["ok"] is False and reply["error"]["code"] == "bad_header"

    async def test_low_space_is_refused_from_the_header(self, rig, port, monkeypatch) -> None:
        import rsc_host.chat.service as service

        monkeypatch.setattr(service, "free_mb", lambda _d: 205)
        async with _connect(port, "/files/upload") as ws:
            await ws.send(json.dumps({"name": "a.bin", "mime": "x", "size": 6 * MIB}))
            assert json.loads(await ws.recv())["error"]["code"] == "storage_low"
        assert (await upload(port, "b.bin", bytes(MIB), "x"))["ok"] is True  # 204 MB left

    async def test_third_upload_at_once_is_busy(self, rig, port) -> None:
        holders = []
        for n in range(2):
            ws = await _connect(port, "/files/upload")
            await ws.send(json.dumps({"name": f"{n}.txt", "mime": "text/plain", "size": 10}))
            await ws.send(b"1")
            holders.append(ws)
        await asyncio.sleep(0.05)
        reply = await upload(port, "third.txt", b"abc")
        assert reply["error"]["code"] == "busy"
        for ws in holders:
            await ws.close()
        await asyncio.sleep(0.05)
        assert (await upload(port, "fourth.txt", b"abc"))["ok"] is True  # places freed
        assert await sql(rig, "SELECT name FROM files") == [("fourth.txt",)]

    async def test_stalled_upload_times_out(self, rig, serve) -> None:
        port = await serve(idle_timeout_s=0.2)
        async with _connect(port, "/files/upload") as ws:  # no header at all
            assert json.loads(await ws.recv())["error"]["code"] == "timeout"
        async with _connect(port, "/files/upload") as ws:  # header, then silence
            await ws.send(json.dumps({"name": "a.txt", "mime": "text/plain", "size": 10}))
            await ws.send(b"12")
            assert json.loads(await ws.recv())["error"]["code"] == "timeout"
        assert await sql(rig, "SELECT COUNT(*) FROM files") == [(0,)]

    async def test_without_chat(self, serve) -> None:
        port = await serve(get_chat=lambda: None)
        reply = await upload(port, "a.txt", b"abc")
        assert reply["error"]["code"] == "chat_unavailable"
        header, _, _ = await download(port, {"id": "x"})
        assert header["error"]["code"] == "chat_unavailable"


# ---- unsent files ----


class TestUnsent:
    async def test_deleted_after_the_hour(self, rig, port, monkeypatch) -> None:
        import rsc_host.chat.service as service

        monkeypatch.setattr(service, "UNSENT_TTL_S", 0.5)
        expired = await uploaded(port, "a.txt", "abc")
        sent = await uploaded(port, "b.txt", "abc")
        await ask(rig, file_ids=[sent])  # sending stops its timer
        await asyncio.sleep(0.8)
        assert await sql(rig, "SELECT id FROM files") == [(sent,)]
        ack = await rig.cmd("chat.send", text="Too late", file_ids=[expired])
        assert ack.code == ErrorCode.BAD_FILE

    async def test_deleted_at_start(self, tmp_path, fake) -> None:
        first = await Rig(tmp_path, fake).start()
        try:
            await first.chat.add_upload("a.txt", "text/plain", b"abc")
        finally:
            await first.stop()
        (tmp_path / "export-0123.zip.part").write_bytes(b"left by a crash")
        second = await Rig(tmp_path, fake).start()
        try:
            assert await sql(second, "SELECT COUNT(*) FROM files") == [(0,)]
            assert not list(tmp_path.glob("export-*.part"))
        finally:
            await second.stop()


# ---- chat.send with files ----


class TestSend:
    async def test_attaches_and_shows_files(self, rig, port, fake) -> None:
        md = await uploaded(port, "notes.md", NOTES, "text/markdown")
        png = await uploaded(port, "photo.png", b"\x89PNG\r\n\x1a\n" + bytes(100), "image/png")
        result = await ask(rig, "Explain my notes", file_ids=[md, png])
        turn = rig.of("chat.turn", result["turn_id"])[0]
        assert turn["files"] == [
            {"id": md, "name": "notes.md", "mime": "text/markdown", "size": 9200,
             "readable": True, "read_chars": 1500, "deleted": False},
            {"id": png, "name": "photo.png", "mime": "image/png", "size": 108,
             "readable": False, "read_chars": 0, "deleted": False},
        ]
        page = await rig.ok("chat.get", id=result["conversation_id"])
        question, answer = page["messages"]
        assert question["text"] == "Explain my notes"  # the question alone
        assert question["files"] == turn["files"] and answer["files"] == []
        assert page["pinned"] == {"file_ids": [md], "read_chars": 1500, "total_chars": 9200}
        status = await rig.ok("chat.status")
        assert status["pinned"] == page["pinned"]  # the current chat's

        [prompt] = prompts(fake)
        assert [m["role"] for m in prompt] == ["system", "user", "user"]
        assert prompt[1]["content"] == PIN_HEAD + NOTES[:1500]
        assert prompt[2]["content"] == "Explain my notes"

    async def test_files_share_the_cap_in_order(self, rig, port, fake) -> None:
        first = await uploaded(port, "b.md", "b" * 1000)
        second = await uploaded(port, "a.txt", "a" * 900)
        result = await ask(rig, file_ids=[first, second])
        files = rig.of("chat.turn", result["turn_id"])[0]["files"]
        assert [(f["name"], f["read_chars"]) for f in files] == [("b.md", 1000), ("a.txt", 500)]
        assert prompts(fake)[0][1]["content"] == (
            "The student shared b.md:\n" + "b" * 1000 + "\n\n"
            "The student shared a.txt (first 500 of 900 characters):\n" + "a" * 500
        )

    async def test_non_utf8_txt_is_stored_not_read(self, rig, port, fake) -> None:
        bad = await uploaded(port, "notes.txt", b"\xff\xfe\x00bad")
        result = await ask(rig, "Read it", file_ids=[bad])
        files = rig.of("chat.turn", result["turn_id"])[0]["files"]
        assert (files[0]["readable"], files[0]["read_chars"]) == (False, 0)
        assert [m["role"] for m in prompts(fake)[0]] == ["system", "user"]  # no pin
        assert (await rig.ok("chat.get", id=result["conversation_id"]))["pinned"] is None

    async def test_bom_and_case(self, rig, port, fake) -> None:
        file_id = await uploaded(port, "NOTES.TXT", b"\xef\xbb\xbfHello")
        await ask(rig, file_ids=[file_id])
        assert prompts(fake)[0][1]["content"] == "The student shared NOTES.TXT:\nHello"

    @pytest.mark.parametrize("problem", ["unknown", "sent", "twice"])
    async def test_bad_file_refuses_the_whole_send(self, rig, port, problem) -> None:
        good = await uploaded(port, "a.txt", "abc")
        if problem == "unknown":
            ids = [good, "0" * 32]
        elif problem == "sent":
            await ask(rig, file_ids=[good])
            ids = [good]
        else:
            ids = [good, good]
        before = len((await rig.ok("chat.list"))["chats"])
        turns = len(rig.of("chat.turn"))
        ack = await rig.cmd("chat.send", text="With files", file_ids=ids)
        assert ack.code == ErrorCode.BAD_FILE
        assert rig.chat.robot.state == "idle"
        assert len(rig.of("chat.turn")) == turns
        assert len((await rig.ok("chat.list"))["chats"]) == before  # nothing saved
        if problem != "sent":
            assert await sql(rig, "SELECT message_id FROM files") == [(None,)]  # still unsent

    async def test_more_than_five_is_invalid(self, rig, port) -> None:
        ids = [await uploaded(port, f"{n}.txt", "x") for n in range(6)]
        ack = await rig.cmd("chat.send", text="Six", file_ids=ids)
        assert ack.code == ErrorCode.INVALID_ARGS
        assert (await rig.cmd("chat.send", text="Five", file_ids=ids[:5])).ok


# ---- the pin ----


ANSWER = "A" * 289 + "."  # with a 3-character question, about 98 tokens a turn


class TestPin:
    async def test_same_start_every_turn_and_smaller_history(self, rig, port, fake) -> None:
        fake.answer = ANSWER
        notes = await uploaded(port, "notes.md", NOTES)
        chat_id = (await ask(rig, "Read this", file_ids=[notes]))["conversation_id"]
        for n in (2, 3, 4):
            await ask(rig, f"Q{n}?", conversation_id=chat_id)
        requests = prompts(fake)
        system, pin = requests[0][0], requests[0][1]
        assert pin == {"role": "user", "content": PIN_HEAD + NOTES[:1500]}
        for messages in requests:
            assert messages[:2] == [system, pin]  # byte for byte
        # Grows only at the end: each prompt (less its question) starts the next.
        assert requests[2][:-1] == requests[1][:-1] + requests[1][-1:] + [
            {"role": "assistant", "content": ANSWER}
        ]
        # 800 - ~521 tokens leaves room for two turns; three halve to one.
        assert [sum(m["role"] == "assistant" for m in r) for r in requests] == [0, 1, 2, 1]


    async def test_without_a_pin_the_history_is_bigger(self, rig, fake) -> None:
        fake.answer = ANSWER
        chat_id = (await ask(rig, "Read this"))["conversation_id"]
        for n in (2, 3, 4):
            await ask(rig, f"Q{n}?", conversation_id=chat_id)
        assert [sum(m["role"] == "assistant" for m in r) for r in prompts(fake)] == [0, 1, 2, 3]

    async def test_new_file_replaces_then_delete_falls_back(self, rig, port, fake) -> None:
        a = await uploaded(port, "a.md", "first file")
        chat_id = (await ask(rig, "One", file_ids=[a]))["conversation_id"]
        png = await uploaded(port, "p.png", b"png", "image/png")
        await ask(rig, "Two", conversation_id=chat_id, file_ids=[png])  # not readable: keeps a
        b = await uploaded(port, "b.md", "second file")
        await ask(rig, "Three", conversation_id=chat_id, file_ids=[b])
        await ask(rig, "Four", conversation_id=chat_id)
        pins = [r[1]["content"] for r in prompts(fake)]
        assert pins[:2] == ["The student shared a.md:\nfirst file"] * 2
        assert pins[2:] == ["The student shared b.md:\nsecond file"] * 2

        assert await rig.ok("chat.file.delete", id=b) == {"deleted": True}
        await ask(rig, "Five", conversation_id=chat_id)
        assert prompts(fake)[-1][1]["content"] == "The student shared a.md:\nfirst file"
        page = await rig.ok("chat.get", id=chat_id)
        assert page["pinned"]["file_ids"] == [a]

        await rig.ok("chat.file.delete", id=a)
        await ask(rig, "Six", conversation_id=chat_id)
        assert prompts(fake)[-1][1]["role"] == "user"
        assert not prompts(fake)[-1][1]["content"].startswith("The student shared")
        assert (await rig.ok("chat.get", id=chat_id))["pinned"] is None

    async def test_pin_belongs_to_its_chat(self, rig, port, fake) -> None:
        a = await uploaded(port, "a.md", "only here")
        await ask(rig, "One", file_ids=[a])
        await ask(rig, "Other chat")
        assert [m["role"] for m in prompts(fake)[-1]] == ["system", "user"]
        assert (await rig.ok("chat.status"))["pinned"] is None


# ---- chat.file.delete ----


class TestFileDelete:
    async def test_keeps_name_and_size(self, rig, port) -> None:
        file_id = await uploaded(port, "notes.md", NOTES)
        result = await ask(rig, file_ids=[file_id])
        message_id = (await rig.ok("chat.get", id=result["conversation_id"]))["messages"][0]["id"]
        assert await rig.ok("chat.file.delete", id=file_id) == {"deleted": True}
        await rig.until(lambda: rig.of("chat.file.deleted"))
        assert rig.of("chat.file.deleted") == [{
            "id": file_id, "conversation_id": result["conversation_id"],
            "message_id": message_id,
        }]
        page = await rig.ok("chat.get", id=result["conversation_id"])
        file = page["messages"][0]["files"][0]
        assert (file["name"], file["size"], file["deleted"]) == ("notes.md", 9200, True)
        assert await sql(rig, "SELECT length(data) FROM files") == [(0,)]
        header, _, _ = await download(port, {"id": file_id})
        assert header["error"]["code"] == "not_found"
        # Again: still fine, no second event.
        assert await rig.ok("chat.file.delete", id=file_id) == {"deleted": True}
        await rig.ok("chat.status")
        await asyncio.sleep(0.05)
        assert len(rig.of("chat.file.deleted")) == 1

    async def test_unsent_file_is_removed(self, rig, port) -> None:
        file_id = await uploaded(port, "draft.md", "draft")
        await rig.ok("chat.file.delete", id=file_id)
        await rig.until(lambda: rig.of("chat.file.deleted"))
        assert rig.of("chat.file.deleted") == [
            {"id": file_id, "conversation_id": None, "message_id": None}
        ]
        assert await sql(rig, "SELECT COUNT(*) FROM files") == [(0,)]
        ack = await rig.cmd("chat.send", text="Hi", file_ids=[file_id])
        assert ack.code == ErrorCode.BAD_FILE

    async def test_unknown(self, rig) -> None:
        assert (await rig.cmd("chat.file.delete", id="nope")).code == ErrorCode.INVALID_ARGS


# ---- /files/download ----


class TestDownload:
    async def test_same_bytes_in_256_kib_frames(self, rig, port) -> None:
        data = bytes(range(256)) * 2400  # 614,400 bytes
        file_id = await uploaded(port, "data.bin", data, "application/x")
        header, body, frames = await download(port, {"id": file_id})
        assert header == {"ok": True, "name": "data.bin", "mime": "application/x",
                          "size": len(data)}
        assert body == data
        assert frames == [262144, 262144, len(data) - 2 * 262144]

    async def test_empty_file(self, port) -> None:
        file_id = await uploaded(port, "empty.txt", b"")
        header, body, frames = await download(port, {"id": file_id})
        assert header["size"] == 0 and body == b"" and frames == []

    @pytest.mark.parametrize("request_, code", [
        ({"id": "0" * 32}, "not_found"),
        ({"id": 5}, "bad_header"),
        ({"nothing": True}, "bad_header"),
        ({"id": "x", "export": True}, "bad_header"),
        ({"export": False}, "bad_header"),
    ])
    async def test_refusals(self, port, request_, code) -> None:
        header, _, _ = await download(port, request_)
        assert header["ok"] is False and header["error"]["code"] == code


# ---- the export ----


class TestExport:
    async def test_refused_with_research_off(self, rig, port) -> None:
        header, _, _ = await download(port, {"export": True})
        assert header["error"]["code"] == "not_research"

    async def test_waiting_alone_is_enough(self, rig, port) -> None:
        await rig.ok("research.set", waiting=True)
        header, body, _ = await download(port, {"export": True})
        assert header["ok"] is True and zipfile.is_zipfile(_tmp_zip(rig, body))

    async def test_the_zip(self, rig, port, fake, tmp_path) -> None:
        await rig.ok("research.set", measure=True, participant="P07")
        notes = NOTES.encode()
        image = b"\x89PNG" + bytes(5000)
        ids = [await uploaded(port, "notes.md", notes),
               await uploaded(port, "notes.md", b"second copy"),
               await uploaded(port, "photo.png", image, "image/png")]
        first = await ask(rig, "Explain", file_ids=ids)
        gone = await uploaded(port, "gone.txt", "deleted later")
        await ask(rig, "And this", conversation_id=first["conversation_id"], file_ids=[gone])
        await rig.ok("chat.file.delete", id=gone)
        second = await ask(rig, "Another chat")
        await uploaded(port, "unsent.txt", "never sent")

        t0 = time.time()
        header, body, frames = await download(port, {"export": True})
        assert header["ok"] is True and header["mime"] == "application/zip"
        assert re.fullmatch(r"rsc-export-s0007-\d{8}-\d{4}\.zip", header["name"])
        assert header["size"] == len(body) and max(frames) <= 262144
        # The temporary files go (just after the close), then the log line is queued.
        await _until(lambda: not list(tmp_path.glob("export-*")))

        out = tmp_path / "unzipped"
        with zipfile.ZipFile(_tmp_zip(rig, body)) as zf:
            assert zf.testzip() is None
            names = set(zf.namelist())
            zf.extractall(out)
        cid = first["conversation_id"]
        assert {"manifest.json", "chats.db", "chats.json",
                f"files/{cid}/notes.md", f"files/{cid}/notes (2).md",
                f"files/{cid}/photo.png"} <= names
        assert any(n.startswith("timing/startup-0007-") for n in names)
        assert not any("gone" in n or "unsent" in n for n in names)

        manifest = json.loads((out / "manifest.json").read_text())
        assert manifest["robot"] == "testbot" and manifest["host_version"] == "9.9.9"
        assert manifest["startup_count"] == 7
        assert (manifest["measure"], manifest["waiting"]) == (True, False)
        assert abs(manifest["made_at"] - t0) < 30

        assert (out / "files" / cid / "notes.md").read_bytes() == notes
        assert (out / "files" / cid / "notes (2).md").read_bytes() == b"second copy"
        assert (out / "files" / cid / "photo.png").read_bytes() == image

        db = sqlite3.connect(out / "chats.db")
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("SELECT COUNT(*) FROM conversations").fetchone() == (2,)
        stored = dict(db.execute("SELECT name, size FROM files WHERE deleted=0").fetchall())
        db.close()
        assert stored["photo.png"] == len(image)

        chats = {c["id"]: c for c in json.loads((out / "chats.json").read_text())["chats"]}
        assert set(chats) == {cid, second["conversation_id"]}
        messages = chats[cid]["messages"]
        assert [m["text"] for m in messages if m["role"] == "user"] == ["Explain", "And this"]
        paths = [f["path"] for f in messages[0]["files"]]
        assert paths == [f"files/{cid}/notes.md", f"files/{cid}/notes (2).md",
                         f"files/{cid}/photo.png"]
        deleted = messages[2]["files"][0]
        assert (deleted["name"], deleted["deleted"], deleted["path"]) == ("gone.txt", True, None)
        assert messages[0]["files"][0]["read_chars"] == 1500

        report = subprocess.run(
            [sys.executable, str(REPORT), "--csv", str(out / "timing")],
            capture_output=True, text=True, check=True,
        )
        assert report.stdout.count("\n") == 1 + 3  # header and three turns

        lines = await rig.log_lines()
        export_lines = [x for x in lines if x["event"] == "export"]
        assert len(export_lines) == 1 and export_lines[0]["service"] == "file"
        assert export_lines[0]["data"]["bytes"] == len(body)
        assert export_lines[0]["data"]["seconds"] >= 0

    async def test_low_space(self, rig, port, tmp_path, monkeypatch) -> None:
        import rsc_host.chat.export as export

        await rig.ok("research.set", measure=True)
        monkeypatch.setattr(export, "free_mb", lambda _d: 200)
        header, _, _ = await download(port, {"export": True})
        assert header["error"]["code"] == "storage_low"
        assert not list(tmp_path.glob("export-*"))


async def _until(pred: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.01)


def _tmp_zip(rig: Rig, body: bytes) -> Path:
    path = rig.directory / "downloaded.zip"
    path.write_bytes(body)
    return path


# ---- the timing log (FE5) ----


class TestLog:
    async def test_upload_and_request_lines(self, rig, port) -> None:
        await rig.ok("research.set", measure=True)
        notes = await uploaded(port, "secret-notes.md", NOTES)
        await uploaded(port, "photo.png", b"png", "image/png")
        await ask(rig, file_ids=[notes])
        lines = await rig.log_lines()
        uploads = [x for x in lines if (x["service"], x["event"]) == ("file", "upload")]
        assert [x["data"] for x in uploads] == [
            {"size": 9200, "readable": True, "read_chars": 1500},
            {"size": 3, "readable": False, "read_chars": 0},
        ]
        request = next(x for x in lines if x["event"] == "llm_request")
        assert request["data"]["file_characters"] == 1500
        assert request["data"]["window_turns"] == 0
        text = json.dumps(lines)
        assert "secret-notes" not in text and "Photosynthesis" not in text  # L1

    async def test_nothing_while_not_measuring(self, rig, port) -> None:
        await uploaded(port, "a.md", "abc")
        assert not [x for x in await rig.log_lines() if x["service"] == "file"]


def test_read_chars_is_one_constant() -> None:
    assert chat_files.READ_CHARS == 1500  # FA1 (to be checked: FA1-check)

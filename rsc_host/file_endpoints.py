"""``/files/upload`` and ``/files/download`` (step 4, FB4).

Files go over their own WebSockets because messages on ``/`` are capped at
1 MiB. Both are behind the same token check as ``/`` and ``/audio/out`` (the
server checks it before these run). ``plans/step-4-files.md`` §1.2 is the
contract; ``docs/wire-protocol.md`` has it for clients.

**Upload.** One text frame ``{"name", "mime", "size"}``, then binary frames
until ``size`` bytes have come, then one text frame back and the robot closes:
``{"ok": true, "file": {id, name, mime, size, readable}}`` or
``{"ok": false, "error": {code, message}}``. ``too_large``, ``storage_low`` and
``busy`` are decided from the header, before any data is read. A connection
that closes early stores nothing. No frame for :data:`IDLE_TIMEOUT_S` (header
included) ends it with ``timeout``, so a stuck tab can't hold one of the
:data:`MAX_UPLOADS` places (Kevin, 21 Nov). Up to 20 MB is held in memory
until it's stored; two at once is 40 MB at most.

**Download.** One text frame, ``{"id"}`` or ``{"export": true}``. The robot
answers ``{"ok": true, "name", "mime", "size"}``, binary frames of
:data:`FRAME_BYTES`, and closes; or ``{"ok": false, "error"}``. A file is read
a frame at a time on the store's thread. An export (FE2: only while measuring
or waiting is on) is built as a temporary zip by :mod:`rsc_host.chat.export`,
sent, then deleted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

from rsc_host.chat import export
from rsc_host.chat.files import (
    DEFAULT_MIME,
    MAX_FILE_BYTES,
    MAX_MIME_CHARS,
    name_problem,
)
from rsc_host.chat.service import ChatService
from rsc_host.chat.store import StorageFullError
from rsc_host.errors import PeripheralUnavailableError
from rsc_host.state import FREE_FLOOR_MB

log = logging.getLogger(__name__)

IDLE_TIMEOUT_S = 30.0
MAX_UPLOADS = 2
FRAME_BYTES = 256 * 1024
MIB = 1024 * 1024


class _Refused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


async def _answer(ws: ServerConnection, payload: dict[str, Any]) -> None:
    try:
        await ws.send(json.dumps(payload))
        await ws.close()
    except ConnectionClosed:
        pass


def _json_frame(frame: str | bytes) -> dict[str, Any]:
    if not isinstance(frame, str):
        raise _Refused("bad_header", "the first frame must be a JSON text frame")
    try:
        value = json.loads(frame)
    except ValueError as exc:
        raise _Refused("bad_header", "the first frame is not JSON") from exc
    if not isinstance(value, dict):
        raise _Refused("bad_header", "the first frame must be a JSON object")
    return value


def _chat(get_chat: Callable[[], ChatService | None]) -> ChatService:
    chat = get_chat()
    if chat is None or not chat.available or chat.store is None:
        reason = (chat.reason if chat is not None else None) or "chat is not running"
        raise _Refused("chat_unavailable", reason)
    return chat


# ---- upload ----


def _upload_header(value: dict[str, Any]) -> tuple[str, str, int]:
    name, mime, size = value.get("name"), value.get("mime", ""), value.get("size")
    problem = name_problem(name)
    if problem:
        raise _Refused("bad_header", problem)
    if not isinstance(mime, str) or len(mime) > MAX_MIME_CHARS:
        raise _Refused("bad_header", f"mime must be text of at most {MAX_MIME_CHARS} characters")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise _Refused("bad_header", "size must be a whole number of bytes")
    assert isinstance(name, str)
    return name, mime or DEFAULT_MIME, size


def build_file_upload_handler(
    get_chat: Callable[[], ChatService | None],
    *,
    idle_timeout_s: float = IDLE_TIMEOUT_S,
    max_uploads: int = MAX_UPLOADS,
):
    """``get_chat`` returns the running chat service, or None without one."""
    running = 0

    async def _recv(ws: ServerConnection) -> str | bytes:
        try:
            return await asyncio.wait_for(ws.recv(), idle_timeout_s)
        except TimeoutError as exc:
            raise _Refused(
                "timeout", f"nothing arrived for {idle_timeout_s:g} s; nothing was stored"
            ) from exc

    async def handler(ws: ServerConnection) -> None:
        nonlocal running
        try:
            name, mime, size = _upload_header(_json_frame(await _recv(ws)))
            if size > MAX_FILE_BYTES:
                raise _Refused("too_large", f"a file can be at most {MAX_FILE_BYTES // MIB} MB")
            chat = _chat(get_chat)
            if running >= max_uploads:
                raise _Refused("busy", f"{max_uploads} files are uploading; try again shortly")
            space = chat.free_mb()
            if space is not None and space * MIB - size < FREE_FLOOR_MB * MIB:
                raise _Refused(
                    "storage_low",
                    f"the robot would have less than {FREE_FLOOR_MB} MB free after this file",
                )
            running += 1
            try:
                data = bytearray()
                while len(data) < size:
                    frame = await _recv(ws)
                    if isinstance(frame, str):
                        raise _Refused("bad_header", "a text frame arrived before the data ended")
                    if len(data) + len(frame) > size:
                        raise _Refused(
                            "size_mismatch", f"more than the {size} bytes the header said"
                        )
                    data += frame
                try:
                    stored = await chat.add_upload(name, mime, bytes(data))
                except StorageFullError as exc:
                    raise _Refused("storage_low", "the robot's storage is full") from exc
                except PeripheralUnavailableError as exc:
                    raise _Refused("chat_unavailable", str(exc)) from exc
            finally:
                running -= 1
        except _Refused as exc:
            log.info("/files/upload refused: %s (%s)", exc.code, exc.message)
            await _answer(ws, _error(exc.code, exc.message))
            return
        except ConnectionClosed:
            log.info("/files/upload: closed before the end; nothing stored")
            return
        await _answer(ws, {"ok": True, "file": stored})

    return handler


# ---- download ----


def build_file_download_handler(
    get_chat: Callable[[], ChatService | None],
    *,
    robot_name: str,
    host_version: str,
):
    async def _send_file(ws: ServerConnection, chat: ChatService, file_id: object) -> None:
        if not isinstance(file_id, str):
            raise _Refused("bad_header", "id must be text")
        store = chat.store
        assert store is not None
        meta = await store.file_meta(file_id)
        if meta is None or meta["deleted"]:
            raise _Refused("not_found", "no such file")
        await ws.send(json.dumps({
            "ok": True, "name": meta["name"], "mime": meta["mime"], "size": meta["size"],
        }))
        offset = 0
        while offset < meta["size"]:
            chunk = await store.read_file(meta["rowid"], offset, FRAME_BYTES)
            if not chunk:  # deleted while sending
                await ws.close(code=1011, reason="file deleted")
                return
            await ws.send(chunk)
            offset += len(chunk)
        await ws.close()

    async def _send_export(ws: ServerConnection, chat: ChatService) -> None:
        if not chat.research_on():
            raise _Refused("not_research", "export works only while research mode is on")
        directory = chat.directory
        store = chat.store
        assert directory is not None and store is not None and chat.startup_count is not None
        started = time.perf_counter()
        made_at = time.time()
        manifest = export.Manifest(
            robot=robot_name, host_version=host_version,
            startup_count=chat.startup_count, made_at=made_at,
            measure=chat.research.measure, waiting=chat.research.waiting,
        )
        loop = asyncio.get_running_loop()
        try:
            path = await loop.run_in_executor(
                None, export.build, directory, store.path, manifest
            )
        except export.ExportSpaceError as exc:
            raise _Refused("storage_low", str(exc)) from exc
        try:
            size = path.stat().st_size
            await ws.send(json.dumps({
                "ok": True,
                "name": export.zip_name(chat.startup_count, time.localtime(made_at)),
                "mime": export.MIME, "size": size,
            }))
            with open(path, "rb") as fh:
                while chunk := await loop.run_in_executor(None, fh.read, FRAME_BYTES):
                    await ws.send(chunk)
            await ws.close()
            chat.research.log("file", "export", data={
                "bytes": size, "seconds": round(time.perf_counter() - started, 3),
            })
        finally:
            path.unlink(missing_ok=True)

    async def handler(ws: ServerConnection) -> None:
        try:
            request = _json_frame(await ws.recv())
            chat = _chat(get_chat)
            if request.get("export") is True and "id" not in request:
                await _send_export(ws, chat)
            elif "id" in request and "export" not in request:
                await _send_file(ws, chat, request["id"])
            else:
                raise _Refused("bad_header", 'send {"id"} or {"export": true}')
        except _Refused as exc:
            log.info("/files/download refused: %s (%s)", exc.code, exc.message)
            await _answer(ws, _error(exc.code, exc.message))
        except ConnectionClosed:
            log.info("/files/download: closed before the end")

    return handler

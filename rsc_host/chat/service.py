"""Chat: the verbs, the turn, and its events (step 3), and files (step 4).

One answer at a time for the whole robot (C1). ``chat.send`` claims the robot
as its first, synchronous statement (:meth:`RobotState.claim`), saves the
question, publishes ``chat.turn`` and acks at once; the answer runs as a task
the service keeps a strong reference to. That task always ends in
:meth:`ChatService._finish_turn`, which saves the answer, publishes
``chat.done`` and frees the robot, whatever happened (REVIEW-2 CH6).

The answer streams as ``chat.delta`` events, one per sentence or after 1 s
without one (S3-21), each numbered from 0 and saved as it goes, so a console
that reloads, opens late or misses an event catches up with ``chat.get``
(C6, REVIEW-2 CH3). ``chat.done`` carries the whole final text.

Stopping (``chat.stop``, a delete, a power-off, the daemon stopping) cuts the
socket to Ollama at once, also while the model is still loading or reading the
prompt (REVIEW-2 CH1). Only a last line with ``done: true`` means ``done``
(CH2).

**Files (step 4).** ``/files/upload`` stores a file through
:meth:`ChatService.add_upload`; ``chat.send`` names it in ``file_ids``. Each
unsent file has a timer that deletes it after an hour (FB1), and every start
deletes what's left. The prompt carries the chat's pinned file
(:meth:`ChatStore.pinned`, :mod:`rsc_host.chat.files`).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from rsc_host.chat.export import remove_leftovers
from rsc_host.chat.files import (
    MAX_FILES_PER_QUESTION,
    READ_CHARS,
    UNSENT_TTL_S,
    examine,
    pin_message,
    pinned_summary,
)
from rsc_host.chat.history import (
    CHARS_PER_TOKEN,
    build_messages,
    target_for_unnamed_question,
)
from rsc_host.chat.llm import ChatStream, LlmClient, LlmError, ThinkFilter
from rsc_host.chat.store import ChatStore, StorageFullError
from rsc_host.dispatch import Dispatcher
from rsc_host.errors import PeripheralUnavailableError
from rsc_host.events import EventBus
from rsc_host.protocol import Event
from rsc_host.research import Research, TurnLog
from rsc_host.robot_state import RobotState
from rsc_host.settings import Settings
from rsc_host.state import FREE_FLOOR_MB, free_mb

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 2000
TURN_TIMEOUT_S = 180.0      # S3-29
DELTA_IDLE_S = 1.0          # S3-21
WARMUP_RETRY_S = 30.0       # S3-28
LIST_LIMIT = 200            # S3-09
GET_LIMIT_DEFAULT = 50      # S3-10
GET_LIMIT_MAX = 200
SOURCE_CONSOLE = "console"
STORAGE_FULL = f"Storage full: less than {FREE_FLOOR_MB} MB free on the robot"

_SENTENCE_END = re.compile(r"[.!?][ \n]|\n")
_ENDS_SENTENCE = re.compile(r"[.!?][\"')\]]*$")
_SENTENCE_STOP = re.compile(r"[.!?][\"')\]]*(?=\s)")


def make_title(text: str) -> str:
    """S3-30, the console's rule: over 42 characters, the first 40 and "…"."""
    return text[:40] + "…" if len(text) > 42 else text


def split_sentences(text: str) -> tuple[list[str], str]:
    """Complete pieces (S3-21) and what's left over."""
    pieces: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(text):
        pieces.append(text[start:match.end()])
        start = match.end()
    return pieces, text[start:]


def drop_unfinished(text: str) -> str:
    """The answer the 200-token cap ended, without its unfinished last
    sentence (C5). With no finished sentence the text stays as it is."""
    stripped = text.rstrip()
    if _ENDS_SENTENCE.search(stripped):
        return stripped
    stops = list(_SENTENCE_STOP.finditer(stripped))
    if not stops:
        return stripped
    return stripped[: stops[-1].end()]


@dataclass
class _Turn:
    turn_id: str
    source: str
    question: str
    tlog: TurnLog
    file_ids: list[str] = field(default_factory=list)
    conversation_id: str | None = None
    new_chat: bool = False
    stream: ChatStream | None = None
    stop_reason: str | None = None
    stopped_by: str | None = None
    fail_reason: str | None = None
    answer_id: int | None = None
    answer_created_at: float | None = None
    sent: str = ""
    next_index: int = 0
    ending: bool = False
    task: asyncio.Task[None] | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Result:
    outcome: str
    reason: str | None
    text: str
    truncated: bool = False


class ChatService:
    def __init__(
        self,
        *,
        bus: EventBus,
        directory: Path | None,
        unavailable_reason: str | None,
        startup_count: int | None,
        robot: RobotState,
        settings: Settings,
        research: Research,
        llm: LlmClient,
        turn_timeout_s: float = TURN_TIMEOUT_S,
        warmup_retry_s: float = WARMUP_RETRY_S,
    ) -> None:
        self._bus = bus
        self._directory = directory
        self._startup_count = startup_count
        self.robot = robot
        self.settings = settings
        self.research = research
        self.llm = llm
        self.turn_timeout_s = turn_timeout_s
        self.warmup_retry_s = warmup_retry_s

        self.store: ChatStore | None = None
        self.available = False
        self.reason: str | None = unavailable_reason or "chat has not started"
        self.active_id: str | None = None          # never kept across a start
        self.last_turn_end: float | None = None    # time.monotonic()
        self.llm_ready = False
        self.llm_error: str | None = None

        self._turn: _Turn | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._warm_task: asyncio.Task[None] | None = None
        self._warm_stream: ChatStream | None = None
        self._system_task: asyncio.Task[None] | None = None
        self._unsent: dict[str, asyncio.TimerHandle] = {}   # FB1's one-hour timers

    # ---- lifecycle ----

    async def start(self) -> None:
        if self._directory is not None:
            store = ChatStore(self._directory, self._startup_count)
            try:
                await store.open()
            except Exception as exc:
                log.exception("chat database could not be opened")
                self.reason = f"chat database unavailable: {exc}"
                await store.close()
            else:
                self.store = store
                self.available = True
                self.reason = None
                await self._clean_at_start(store)
        if not self.available:
            log.warning("chat is unavailable: %s", self.reason)
        loop = asyncio.get_running_loop()
        self._system_task = loop.create_task(self._watch_system())
        self._warm_task = loop.create_task(self._warm_loop())

    async def _clean_at_start(self, store: ChatStore) -> None:
        """FB1: no unsent file outlives a start; nor does an export's leftover."""
        try:
            removed = await store.delete_unsent()
            if removed:
                log.info("deleted %d unsent file(s) at start", removed)
        except Exception:
            log.exception("unsent files could not be deleted at start")
        if self._directory is not None:
            remove_leftovers(self._directory)

    async def stop(self) -> None:
        """Stop first on shutdown: cuts Ollama, ends the turn (``restart``)."""
        for handle in self._unsent.values():
            handle.cancel()
        self._unsent.clear()
        await self.stop_turn("restart", wait=True)
        for task in (self._warm_task, self._system_task):
            if task is not None:
                task.cancel()
        if self._warm_stream is not None:
            self._warm_stream.cut()
        for task in (self._warm_task, self._system_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        if self.store is not None:
            await self.store.close()
            self.store = None
        self.available = False
        self.reason = "chat has stopped"

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _publish(self, topic: str, data: dict[str, Any]) -> None:
        await self._bus.publish(Event(topic=topic, source="host", data=data))

    def _require_available(self) -> ChatStore:
        if not self.available or self.store is None:
            raise PeripheralUnavailableError(self.reason or "chat is unavailable")
        return self.store

    @property
    def directory(self) -> Path | None:
        """The state folder (``chats.db``, ``logs/``), None without one."""
        return self._directory

    @property
    def startup_count(self) -> int | None:
        return self._startup_count

    def free_mb(self) -> int | None:
        return free_mb(self._directory)

    def storage_ok(self) -> bool:
        space = self.free_mb()
        return self.available and space is not None and space >= FREE_FLOOR_MB

    # ---- the verbs ----

    async def send(
        self, text: str, conversation_id: str | None, file_ids: list[str] | None = None
    ) -> dict[str, Any]:
        turn_id = uuid.uuid4().hex
        self.robot.claim(turn_id)  # first statement: raises "The robot is answering"
        turn = _Turn(
            turn_id=turn_id, source=SOURCE_CONSOLE, question=text,
            tlog=self.research.turn_log(turn_id), file_ids=list(file_ids or []),
        )
        self._turn = turn
        try:
            store = self._require_available()
            space = self.free_mb()
            if space is not None and space < FREE_FLOOR_MB:
                raise PeripheralUnavailableError(STORAGE_FULL)
            now = time.time()
            if conversation_id is None:
                chat_id, new_title = uuid.uuid4().hex, make_title(text)
            else:
                chat_id, new_title = conversation_id, None
            try:
                saved = await store.add_question(
                    chat_id, new_title, turn_id, text, turn.source, now, turn.file_ids
                )
            except StorageFullError as exc:
                raise PeripheralUnavailableError(STORAGE_FULL) from exc
            if saved is None:
                raise KeyError(f"unknown chat: {conversation_id}")
            title, files = saved
        except BaseException:
            self._turn = None
            self.robot.set_idle()
            turn.finished.set()
            raise

        turn.conversation_id = chat_id
        turn.new_chat = new_title is not None
        for file_id in turn.file_ids:
            handle = self._unsent.pop(file_id, None)
            if handle is not None:
                handle.cancel()
        turn.tlog.line("chat", "turn_start", {
            "source": turn.source,
            "characters": len(text),
            "conversation": chat_id,
            "new_chat": turn.new_chat,
            "waiting": turn.tlog.waiting,
        })
        await self._publish("chat.turn", {
            "turn_id": turn_id, "conversation_id": chat_id, "text": text,
            "source": turn.source, "new_chat": turn.new_chat, "title": title,
            "files": files,
        })
        if self.active_id != chat_id:  # D5: a turn added moves the current chat
            self.active_id = chat_id
            await self._publish("chat.active", {"conversation_id": chat_id})
        await self._publish("chat.updated", {"conversation_id": chat_id})
        await self.robot.announce(turn.tlog)
        turn.task = self._spawn(self._run_turn(turn))
        return {"turn_id": turn_id, "conversation_id": chat_id, "new_chat": turn.new_chat}

    async def stop_turn(
        self,
        reason: str,
        turn_id: str | None = None,
        *,
        stopped_by: str | None = None,
        wait: bool = False,
    ) -> bool:
        """Stop the running turn (``turn_id``, if given, must match)."""
        turn = self._turn
        if turn is None or (turn_id is not None and turn.turn_id != turn_id):
            return False
        stopped = False
        if not turn.ending and turn.stop_reason is None:
            turn.stop_reason = reason
            turn.stopped_by = stopped_by
            stopped = True
        if turn.stream is not None:
            turn.stream.cut()
        if wait:
            await turn.finished.wait()
        return stopped

    def status(self) -> dict[str, Any]:
        turn = self._turn
        llm: dict[str, Any] = {"model": self.llm.model, "ready": self.llm_ready}
        if self.llm_error:
            llm["error"] = self.llm_error
        out: dict[str, Any] = {
            "available": self.available,
            "state": self.robot.state,
            "turn_id": turn.turn_id if turn else None,
            "conversation_id": turn.conversation_id if turn else None,
            "active_id": self.active_id,
            "storage_ok": self.storage_ok(),
            "free_mb": self.free_mb(),
            "llm": llm,
            "startup_count": self._startup_count,
        }
        if not self.available:
            out["reason"] = self.reason
        return out

    async def status_with_pin(self) -> dict[str, Any]:
        """``chat.status``: :meth:`status` and the current chat's ``pinned``."""
        out = self.status()
        out["pinned"] = None
        if self.available and self.store is not None and self.active_id is not None:
            out["pinned"] = pinned_summary(
                await self.store.pinned(self.active_id, with_text=False)
            )
        return out

    async def list_chats(self) -> dict[str, Any]:
        store = self._require_available()
        return {"chats": await store.list_chats(LIST_LIMIT), "active_id": self.active_id}

    async def get_chat(self, chat_id: str, before: int | None, limit: int) -> dict[str, Any]:
        store = self._require_available()
        page = await store.get_chat(chat_id, before, limit)
        if page is None:
            raise KeyError(f"unknown chat: {chat_id}")
        messages: list[dict[str, Any]] = page["messages"]
        streaming = None
        turn = self._turn
        # From memory, after the read: the streaming answer's text and
        # next_index always agree, whatever the database had caught up to.
        if turn is not None and turn.conversation_id == chat_id:
            streaming = {"turn_id": turn.turn_id, "next_index": turn.next_index}
            if turn.answer_id is not None:
                row = next((m for m in messages if m["id"] == turn.answer_id), None)
                if row is not None:
                    row["text"], row["status"] = turn.sent, "streaming"
                elif before is None:
                    messages.append({
                        "id": turn.answer_id, "turn_id": turn.turn_id, "role": "assistant",
                        "text": turn.sent, "status": "streaming", "source": turn.source,
                        "created_at": turn.answer_created_at, "truncated": False,
                        "reason": None, "files": [],
                    })
        pinned = pinned_summary(await store.pinned(chat_id, with_text=False))
        return {
            "id": chat_id, "title": page["title"], "messages": messages,
            "more": page["more"], "streaming": streaming, "pinned": pinned,
        }

    async def delete(self, chat_id: str) -> dict[str, Any]:
        store = self._require_available()
        await self._stop_turn_in(chat_id)
        if not await store.delete_chat(chat_id):
            raise KeyError(f"unknown chat: {chat_id}")
        # A question sent into it while the first stop was settling.
        await self._stop_turn_in(chat_id)
        await self._after_delete({"conversation_id": chat_id, "deleted": True},
                                 clear=self.active_id == chat_id)
        return {"id": chat_id}

    async def delete_all(self) -> dict[str, Any]:
        store = self._require_available()
        await self.stop_turn("deleted", wait=True)
        count = await store.delete_all()
        await self.stop_turn("deleted", wait=True)
        await self._after_delete({"deleted": True}, clear=self.active_id is not None)
        return {"deleted": count}

    async def delete_file(self, file_id: str) -> dict[str, Any]:
        """``chat.file.delete`` (FB6): a sent file keeps its name and size."""
        store = self._require_available()
        result = await store.delete_file(file_id)
        if result is None:
            raise KeyError(f"unknown file: {file_id}")
        handle = self._unsent.pop(file_id, None)
        if handle is not None:
            handle.cancel()
        if result["changed"]:
            await self._publish("chat.file.deleted", {
                "id": file_id,
                "conversation_id": result["conversation_id"],
                "message_id": result["message_id"],
            })
        return {"deleted": True}

    async def add_upload(self, name: str, mime: str, data: bytes) -> dict[str, Any]:
        """``/files/upload``'s store step: an unsent file, deleted in an hour
        unless ``chat.send`` names it. Raises ``PeripheralUnavailableError``
        when chat isn't running and :class:`StorageFullError` when SQLite is."""
        store = self._require_available()
        loop = asyncio.get_running_loop()
        readable, chars = await loop.run_in_executor(None, examine, name, data)
        file_id = uuid.uuid4().hex
        await store.add_file(file_id, name, mime, data, readable, chars, time.time())
        self._unsent[file_id] = loop.call_later(
            UNSENT_TTL_S, lambda: self._spawn(self._expire(file_id))
        )
        self.research.log("file", "upload", data={  # FE5: never the name or text
            "size": len(data), "readable": readable,
            "read_chars": min(chars, READ_CHARS) if readable else 0,
        })
        return {"id": file_id, "name": name, "mime": mime, "size": len(data),
                "readable": readable}

    async def _expire(self, file_id: str) -> None:
        self._unsent.pop(file_id, None)
        store = self.store
        if store is None:
            return
        try:
            if await store.delete_unsent(file_id):
                log.info("deleted an unsent file after %.0f s", UNSENT_TTL_S)
        except Exception:
            log.exception("an unsent file could not be deleted")

    def research_on(self) -> bool:
        """FE2: an export needs measuring or waiting on."""
        return self.research.measure or self.research.waiting

    async def _stop_turn_in(self, chat_id: str) -> None:
        turn = self._turn
        if turn is not None and turn.conversation_id == chat_id:
            await self.stop_turn("deleted", wait=True)

    async def _after_delete(self, data: dict[str, Any], *, clear: bool) -> None:
        if clear:
            await self.clear_active()
        await self._publish("chat.updated", data)

    async def clear_active(self) -> None:
        """No current chat: the next unnamed question starts a new one."""
        if self.active_id is not None:
            self.active_id = None
            await self._publish("chat.active", {"conversation_id": None})

    def target_for_unnamed_question(self) -> str | None:
        """Step 6's button calls this (D4, D4a, C11); None means a new chat."""
        return target_for_unnamed_question(
            self.active_id, self.last_turn_end, time.monotonic()
        )

    async def llm_status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"model": self.llm.model, "ready": self.llm_ready}
        error = self.llm_error
        try:
            out["loaded"] = await self.llm.loaded()
        except LlmError as exc:
            out["loaded"] = False
            error = exc.reason
        if error:
            out["error"] = error
        return out

    async def header_info(self) -> dict[str, Any]:
        """Model facts for the research log's header line."""
        from rsc_host.chat.llm import KEEP_ALIVE, OPTIONS, THINK

        return {
            "ollama_version": await self.llm.version(),
            "model": self.llm.model,
            "model_digest": await self.llm.digest(),
            "options": {"think": THINK, "keep_alive": KEEP_ALIVE, "options": dict(OPTIONS)},
        }

    # ---- the turn ----

    async def _run_turn(self, turn: _Turn) -> None:
        self.research.watchdog.start()
        result = _Result("failed", "error", "")
        try:
            result = await self._generate(turn)
        except StorageFullError:
            result = _Result("failed", "storage_full", turn.sent)
        except Exception:
            log.exception("chat turn %s failed", turn.turn_id)
            result = _Result("failed", "error", turn.sent)
        finally:
            await self._finish_turn(turn, result)

    async def _generate(self, turn: _Turn) -> _Result:
        if turn.stop_reason is not None:
            return _Result("stopped", turn.stop_reason, "")
        store = self.store
        assert store is not None and turn.conversation_id is not None
        turns = await store.finished_turns(turn.conversation_id)
        pinned = await store.pinned(turn.conversation_id, with_text=True)
        messages = build_messages(
            self.settings.effective_prompt, turns, turn.question, pin=pin_message(pinned)
        )
        characters = sum(len(m["content"]) for m in messages)
        turn.tlog.line("llm", "llm_request", {
            "messages": len(messages),
            "characters": characters,
            "estimated_tokens": round(characters / CHARS_PER_TOKEN),
            "window_turns": sum(1 for m in messages if m["role"] == "assistant"),
            "file_characters": sum(f.read_chars for f in pinned),
        })
        stream = self.llm.chat(messages)
        turn.stream = stream
        if turn.stop_reason is not None:
            stream.cut()

        loop = asyncio.get_running_loop()
        timer = loop.call_later(self.turn_timeout_s, self._timed_out, turn)
        think = ThinkFilter()
        pending = ""
        last_line: dict[str, Any] | None = None
        error: LlmError | None = None
        request_at = time.perf_counter()
        first_at: float | None = None
        last_at: float | None = None
        last_delta = loop.time()
        try:
            while True:
                wait = None
                if pending:
                    wait = last_delta + DELTA_IDLE_S - loop.time()
                item = await stream.get(wait)
                if item is None:  # 1 s without a sentence end
                    await self._delta(turn, pending)
                    pending, last_delta = "", loop.time()
                    continue
                kind, value = item
                if kind == "error":
                    error = value
                    break
                if kind != "line":
                    break  # "eof" or "cut"
                last_line = value
                last_at = time.perf_counter()
                content = (value.get("message") or {}).get("content") or ""
                if content and first_at is None:
                    first_at = last_at
                    turn.tlog.line("llm", "llm_first_token")
                    turn.answer_created_at = time.time()
                    turn.answer_id = await store.add_message(
                        turn.conversation_id, turn.turn_id, "assistant", "",
                        turn.source, "streaming", turn.answer_created_at,
                    )
                    last_delta = loop.time()
                if content:
                    pending += think.feed(content)
                    pieces, pending = split_sentences(pending)
                    for piece in pieces:
                        await self._delta(turn, piece)
                        last_delta = loop.time()
                if value.get("done"):
                    break
        finally:
            timer.cancel()
            turn.ending = True
            stream.cut()  # harmless after the end; frees Ollama on any early exit

        visible = think.visible(final=True)
        finished = bool(last_line and last_line.get("done"))
        llm_end: dict[str, Any] = {
            "done": finished,
            "done_reason": last_line.get("done_reason") if last_line else None,
            "chunks": stream.chunks,
            "host_first_chunk_s": None if first_at is None else round(first_at - request_at, 6),
            "host_stream_s": (
                None if first_at is None or last_at is None else round(last_at - first_at, 6)
            ),
        }
        for key in ("total_duration", "load_duration", "prompt_eval_count",
                    "prompt_eval_duration", "eval_count", "eval_duration"):
            llm_end[key] = last_line.get(key) if finished and last_line else None
        turn.tlog.line("llm", "llm_end", llm_end)

        if finished:
            truncated = (last_line or {}).get("done_reason") == "length"
            text = drop_unfinished(visible) if truncated else visible.strip()
            self.llm_ready, self.llm_error = True, None
            return _Result("done", None, text, truncated)
        if turn.stop_reason is not None:
            return _Result("stopped", turn.stop_reason, visible.strip())
        if turn.fail_reason is not None:
            return _Result("failed", turn.fail_reason, visible.strip())
        if error is not None:
            if error.reason in ("llm_unavailable", "model_missing"):
                self.llm_ready, self.llm_error = False, error.reason
            log.warning("chat turn %s failed: %s (%s)", turn.turn_id, error.reason, error.detail)
            return _Result("failed", error.reason, visible.strip())
        log.warning("chat turn %s: Ollama's stream ended without done", turn.turn_id)
        return _Result("failed", "error", visible.strip())

    def _timed_out(self, turn: _Turn) -> None:
        if turn.stop_reason is None and not turn.ending:
            turn.fail_reason = "timeout"
            if turn.stream is not None:
                turn.stream.cut()

    async def _delta(self, turn: _Turn, text: str) -> None:
        if not text:
            return
        index = turn.next_index
        turn.next_index += 1
        turn.sent += text
        await self._publish("chat.delta", {"turn_id": turn.turn_id, "index": index, "text": text})
        if self.store is not None and turn.answer_id is not None:
            await self.store.set_text(turn.answer_id, turn.sent)

    async def _finish_turn(self, turn: _Turn, result: _Result) -> None:
        """Always runs: save, log, ``chat.done``, robot idle, ``chat.updated``."""
        turn.ending = True
        worst_lag = self.research.watchdog.stop()
        status = {"done": "done", "stopped": "stopped"}.get(result.outcome, "failed")
        store = self.store
        if store is not None and turn.conversation_id is not None:
            try:
                now = time.time()
                if turn.answer_id is None:
                    await store.add_message(
                        turn.conversation_id, turn.turn_id, "assistant", result.text,
                        turn.source, status, now,
                        reason=result.reason, truncated=result.truncated,
                    )
                else:
                    await store.finish(
                        turn.answer_id, turn.conversation_id, result.text, status,
                        result.reason, result.truncated, now,
                    )
            except StorageFullError:
                log.warning("chat turn %s: answer not saved, storage full", turn.turn_id)
                if result.outcome == "done":
                    result = _Result("failed", "storage_full", result.text, result.truncated)
            except Exception:
                log.exception("chat turn %s: answer not saved", turn.turn_id)
        turn.tlog.line("chat", "turn_end", {
            "outcome": result.outcome,
            "reason": result.reason,
            "stopped_by": turn.stopped_by,
            "truncated": result.truncated,
            "answer_characters": len(result.text),
            "worst_lag_ms": round(worst_lag * 1000, 1),
        })
        turn.tlog.sync()
        self.last_turn_end = time.monotonic()
        self._turn = None
        self.robot.set_idle()  # free before chat.done goes out
        done: dict[str, Any] = {
            "turn_id": turn.turn_id, "conversation_id": turn.conversation_id,
            "outcome": result.outcome, "text": result.text, "truncated": result.truncated,
        }
        if result.reason is not None:
            done["reason"] = result.reason
        try:
            await self._publish("chat.done", done)
            await self.robot.announce(turn.tlog)
            await self._publish("chat.updated", {"conversation_id": turn.conversation_id})
        finally:
            turn.finished.set()

    # ---- background ----

    async def _watch_system(self) -> None:
        """A shutdown or reboot that is going ahead stops the answer (CH12)."""
        async with self._bus.subscribe() as queue:
            while True:
                event = await queue.get()
                if (
                    event.source == "host"
                    and event.topic in ("system.poweroff", "system.reboot")
                    and (event.data or {}).get("pending") is True
                ):
                    await self.stop_turn("restart")

    async def _warm_loop(self) -> None:
        """S3-28: load the model now, and retry every 30 s until it works."""
        while not self.llm_ready:
            if self._turn is None:
                await self._warm_once()
                if self.llm_ready:
                    return
            await asyncio.sleep(self.warmup_retry_s)

    async def _warm_once(self) -> None:
        stream = self.llm.chat([])
        self._warm_stream = stream
        last: dict[str, Any] | None = None
        try:
            while True:
                kind, value = await stream.get()
                if kind == "line":
                    last = value
                    continue
                if kind == "error":
                    self.llm_ready, self.llm_error = False, value.reason
                    log.info("model warm-up failed (%s): %s", value.reason, value.detail)
                    return
                break
            if last and last.get("done"):
                self.llm_ready, self.llm_error = True, None
                log.info("model %s is loaded", self.llm.model)
            elif not stream.was_cut:
                self.llm_error = "error"
        finally:
            stream.cut()
            self._warm_stream = None


# ---- verbs ----


class _SendArgs(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    conversation_id: str | None = None
    file_ids: list[str] = Field(default_factory=list, max_length=MAX_FILES_PER_QUESTION)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be only whitespace")
        return value


class _StopArgs(BaseModel):
    turn_id: str | None = None


class _GetArgs(BaseModel):
    id: str
    before: int | None = None
    limit: int = Field(default=GET_LIMIT_DEFAULT, ge=1, le=GET_LIMIT_MAX)


class _DeleteArgs(BaseModel):
    id: str


class _DeleteAllArgs(BaseModel):
    """Like the power verbs: required, no default, so a caller that forgets it
    gets INVALID_ARGS rather than an empty robot."""

    confirm: bool


class _EmptyArgs(BaseModel):
    pass


def register_chat_verbs(dispatcher: Dispatcher, chat: ChatService) -> None:
    @dispatcher.verb("chat.send", args_model=_SendArgs)
    async def _chat_send(args: _SendArgs) -> dict:
        return await chat.send(args.text, args.conversation_id, args.file_ids)

    @dispatcher.verb("chat.stop", args_model=_StopArgs)
    async def _chat_stop(args: _StopArgs) -> dict:
        stopped = await chat.stop_turn(
            "stopped_by_user", args.turn_id, stopped_by=SOURCE_CONSOLE
        )
        return {"stopped": stopped}

    @dispatcher.verb("chat.status", args_model=_EmptyArgs)
    async def _chat_status(_args: _EmptyArgs) -> dict:
        return await chat.status_with_pin()

    @dispatcher.verb("chat.list", args_model=_EmptyArgs)
    async def _chat_list(_args: _EmptyArgs) -> dict:
        return await chat.list_chats()

    @dispatcher.verb("chat.get", args_model=_GetArgs)
    async def _chat_get(args: _GetArgs) -> dict:
        return await chat.get_chat(args.id, args.before, args.limit)

    @dispatcher.verb("chat.delete", args_model=_DeleteArgs)
    async def _chat_delete(args: _DeleteArgs) -> dict:
        return await chat.delete(args.id)

    @dispatcher.verb("chat.delete_all", args_model=_DeleteAllArgs)
    async def _chat_delete_all(args: _DeleteAllArgs) -> dict:
        if not args.confirm:
            raise ValueError("chat.delete_all requires confirm:true")
        return await chat.delete_all()

    @dispatcher.verb("chat.file.delete", args_model=_DeleteArgs)
    async def _chat_file_delete(args: _DeleteArgs) -> dict:
        return await chat.delete_file(args.id)

    @dispatcher.verb("llm.status", args_model=_EmptyArgs)
    async def _llm_status(_args: _EmptyArgs) -> dict:
        return await chat.llm_status()

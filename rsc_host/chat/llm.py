"""The Ollama client: one streamed ``/api/chat`` request at a time, cuttable.

Standard library only. Each request is read line by line on its own daemon
thread through :class:`http.client.HTTPConnection`, and its lines are handed to
the event loop through an :class:`asyncio.Queue`.

Why not ``urllib`` in ``asyncio.to_thread`` (REVIEW-2 CH1): cancelling the task
doesn't stop the thread. While Ollama loads the model or reads the prompt no
line arrives at all, for seconds to minutes, so a stop flag checked between
lines can't stop it, and ``asyncio.run`` waits for the default executor's
threads on exit, past the unit's ``TimeoutStopSec``. Here :meth:`ChatStream.cut`
calls ``sock.shutdown(SHUT_RDWR)`` from the event loop: the blocked read
returns at once, and Ollama stops generating when its connection closes. The
thread is a daemon thread, so even one still connecting can't hold up exit.

Why a ``done: true`` line is the only "finished" (REVIEW-2 CH2): a chunked
response cut mid-stream ends ``HTTPResponse.readline()`` with a clean empty
read, exactly like a finished one.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import re
import socket
import threading
from collections.abc import Callable
from typing import Any, TypeVar
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

T = TypeVar("T")

#: The one options set (S3-25). Any request with a different ``num_ctx`` makes
#: Ollama reload the model, so every request, the warm-up included, uses this.
OPTIONS: dict[str, int] = {"num_ctx": 2048, "num_predict": 200}
THINK = False
KEEP_ALIVE = -1  # never unloaded (C2)

#: Connecting to Ollama (S3-29). Past this the turn fails ``llm_unavailable``.
CONNECT_TIMEOUT_S = 5.0
#: For the small GETs (``/api/ps``, ``/api/version``, ``/api/tags``), which
#: answer at once when Ollama is healthy.
QUERY_TIMEOUT_S = 5.0


class LlmError(Exception):
    """A request that failed, with the ``chat.done`` reason it maps to."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def request_body(model: str, messages: list[dict[str, str]]) -> dict[str, Any]:
    """The ``/api/chat`` body. Same keys and options for every request."""
    return {
        "model": model,
        "messages": messages,
        "stream": True,
        "think": THINK,
        "keep_alive": KEEP_ALIVE,
        "options": dict(OPTIONS),
    }


def _split_url(url: str) -> tuple[type[http.client.HTTPConnection], str, int]:
    parts = urlsplit(url)
    https = parts.scheme == "https"
    cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if https else 80)
    return cls, host, port


def _in_daemon_thread(fn: Callable[[], T]) -> asyncio.Future[T]:
    """Run blocking ``fn`` on a daemon thread; never holds up process exit."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def _settle(ok: bool, value: Any) -> None:
        if future.done():
            return
        if ok:
            future.set_result(value)
        else:
            future.set_exception(value)

    def _target() -> None:
        try:
            result = fn()
        except BaseException as exc:  # handed to the awaiting task
            ok, value = False, exc
        else:
            ok, value = True, result
        try:
            loop.call_soon_threadsafe(_settle, ok, value)
        except RuntimeError:
            pass  # the loop closed while we were blocked

    threading.Thread(target=_target, name="ollama-query", daemon=True).start()
    return future


class ChatStream:
    """One streamed ``/api/chat`` request.

    :meth:`get` returns ``(kind, value)`` items in order:

    * ``("line", dict)`` for every NDJSON line Ollama sends;
    * then exactly one of ``("eof", None)`` (the stream ended, cleanly or
      not: whether it was *finished* is the last line's ``done``),
      ``("error", LlmError)`` or ``("cut", None)`` after :meth:`cut`.
    """

    def __init__(self, url: str, body: dict[str, Any]) -> None:
        self._url = url
        self._payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._cut = False
        self._finished = False
        self.chunks = 0  # lines received, the host's own count for the log

    def start(self) -> ChatStream:
        self._loop = asyncio.get_running_loop()
        threading.Thread(target=self._run, name="ollama-chat", daemon=True).start()
        return self

    @property
    def was_cut(self) -> bool:
        return self._cut

    def cut(self) -> None:
        """Abandon the request now, from the event loop. Idempotent.

        Shutting the socket down wakes the reading thread whatever it is
        blocked on (headers not sent yet, or between lines) and closes the
        connection, which is what makes Ollama stop generating.
        """
        with self._lock:
            if self._cut:
                return
            self._cut = True
            sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        self._finish(("cut", None))

    async def get(self, timeout: float | None = None) -> tuple[str, Any] | None:
        """The next item, or None if ``timeout`` passes first."""
        if timeout is None:
            return await self._queue.get()
        try:
            return await asyncio.wait_for(self._queue.get(), max(0.0, timeout))
        except TimeoutError:
            return None

    # ---- the reading thread ----

    def _post(self, item: tuple[str, Any]) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._deliver, item)
        except RuntimeError:
            pass  # loop closed: nobody is listening any more

    def _deliver(self, item: tuple[str, Any]) -> None:
        """On the loop: pass lines on until the stream has finished."""
        if item[0] == "line":
            if not self._finished:
                self._queue.put_nowait(item)
        else:
            self._finish(item)

    def _finish(self, item: tuple[str, Any]) -> None:
        if self._finished:
            return
        self._finished = True
        self._queue.put_nowait(item)

    def _run(self) -> None:
        cls, host, port = _split_url(self._url)
        conn = cls(host, port, timeout=CONNECT_TIMEOUT_S)
        got_headers = False
        try:
            try:
                conn.connect()
            except OSError as exc:
                raise LlmError(
                    "llm_unavailable", f"cannot reach Ollama at {self._url}: {exc}"
                ) from exc
            with self._lock:
                if self._cut:
                    return
                self._sock = conn.sock
            # Connect is limited; reading is not (S3-29). Stop works by cutting.
            conn.sock.settimeout(None)
            conn.request(
                "POST", "/api/chat", self._payload,
                {"Content-Type": "application/json", "Accept": "application/x-ndjson"},
            )
            try:
                resp = conn.getresponse()
            except (http.client.HTTPException, OSError) as exc:
                # Closed before answering: nothing listening that can answer.
                raise LlmError(
                    "llm_unavailable", f"Ollama closed the connection: {exc}"
                ) from exc
            got_headers = True
            if resp.status == 404:
                raise LlmError("model_missing", _error_text(resp))
            if resp.status != 200:
                raise LlmError("error", f"Ollama answered {resp.status}: {_error_text(resp)}")
            while True:
                raw = resp.readline()
                if not raw:
                    break
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    line = json.loads(raw)
                except ValueError as exc:
                    raise LlmError("error", f"unreadable line from Ollama: {exc}") from exc
                if isinstance(line, dict) and line.get("error"):
                    raise LlmError("error", str(line["error"]))
                if isinstance(line, dict):
                    self.chunks += 1
                    self._post(("line", line))
            self._post(("eof", None))
        except LlmError as exc:
            if not self._cut:
                self._post(("error", exc))
        except (http.client.HTTPException, OSError) as exc:
            if not self._cut:
                if got_headers:
                    self._post(("eof", None))  # cut mid-stream: no done line
                else:
                    self._post(("error", LlmError("llm_unavailable", str(exc))))
        except Exception as exc:  # never let the thread die silently
            log.exception("ollama reader failed")
            if not self._cut:
                self._post(("error", LlmError("error", f"{type(exc).__name__}: {exc}")))
        finally:
            with contextlib.suppress(Exception):
                conn.close()


def _error_text(resp: http.client.HTTPResponse) -> str:
    try:
        body = resp.read(4096)
        data = json.loads(body)
        if isinstance(data, dict) and "error" in data:
            return str(data["error"])
        return body.decode("utf-8", "replace")
    except Exception:
        return f"HTTP {resp.status}"


def _get_json(url: str, path: str) -> dict[str, Any]:
    cls, host, port = _split_url(url)
    conn = cls(host, port, timeout=QUERY_TIMEOUT_S)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise LlmError("error", f"{path}: HTTP {resp.status}")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise LlmError("error", f"{path}: not an object")
        return data
    except LlmError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise LlmError("llm_unavailable", f"{path}: {exc}") from exc
    except ValueError as exc:
        raise LlmError("error", f"{path}: {exc}") from exc
    finally:
        conn.close()


class LlmClient:
    """Ollama at ``url``, with the one ``model``."""

    def __init__(self, url: str, model: str) -> None:
        self.url = url.rstrip("/")
        self.model = model

    def chat(self, messages: list[dict[str, str]]) -> ChatStream:
        """Start a streamed request; the caller reads it and may cut it."""
        return ChatStream(self.url, request_body(self.model, messages)).start()

    async def query(self, path: str) -> dict[str, Any]:
        return await _in_daemon_thread(lambda: _get_json(self.url, path))

    async def loaded(self) -> bool:
        """Is the model in Ollama's memory right now (``/api/ps``)?"""
        data = await self.query("/api/ps")
        return any(self._is_ours(m) for m in data.get("models") or [])

    async def version(self) -> str | None:
        try:
            return str((await self.query("/api/version")).get("version"))
        except LlmError:
            return None

    async def digest(self) -> str | None:
        """The model's digest, from what's loaded or else what's installed."""
        for path in ("/api/ps", "/api/tags"):
            try:
                data = await self.query(path)
            except LlmError:
                continue
            for m in data.get("models") or []:
                if self._is_ours(m) and m.get("digest"):
                    return str(m["digest"])
        return None

    def _is_ours(self, entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        names = {entry.get("name"), entry.get("model")}
        want = {self.model}
        if ":" not in self.model:
            want.add(f"{self.model}:latest")
        return bool(names & want)


_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL)
_OPEN = "<think>"


class ThinkFilter:
    """Removes ``<think>…</think>`` from streamed text, as it arrives.

    ``think: false`` should leave none, but some models and Ollama versions
    still send them (REVIEW-2 CH9), so they are stripped either way. What
    :meth:`feed` returns only ever extends what it returned before: an
    unclosed block, or the start of a possible ``<think>``, is held back until
    it's resolved. Leading whitespace of the answer is dropped.
    """

    def __init__(self) -> None:
        self.raw = ""
        self._shown = 0  # characters of visible text already returned

    def visible(self, final: bool = False) -> str:
        text = _THINK_BLOCK.sub("", self.raw)
        start = text.find(_OPEN)
        if start >= 0:
            text = text[:start]  # still thinking (or never closed): hidden
        elif not final:
            for n in range(len(_OPEN) - 1, 0, -1):
                if text.endswith(_OPEN[:n]):
                    text = text[:-n]
                    break
        return text.lstrip()

    def feed(self, piece: str) -> str:
        self.raw += piece
        text = self.visible()
        new = text[self._shown:]
        self._shown = max(self._shown, len(text))
        return new

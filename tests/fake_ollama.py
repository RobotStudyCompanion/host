"""A small stand-in for Ollama's HTTP API, standard library only.

Used by the host's chat tests and by the console's end-to-end test
(``../console/tests/e2e``), which imports or runs it from here. The failures
the chat service has to survive are all in the *reading* (a stream that stalls,
one that is cut, a missing model), so this is a real HTTP server on a real
socket rather than a stubbed function.

Endpoints, shaped like Ollama's:

* ``POST /api/chat``   streams NDJSON with chunked transfer encoding, one
  ``{"message": {"content": ...}, "done": false}`` line per piece, then a last
  line with ``"done": true``, ``done_reason`` and Ollama's timing fields. An
  empty ``messages`` list is a warm-up: one ``done_reason: "load"`` line.
* ``GET /api/ps``      the loaded model, once a chat request has been answered.
* ``GET /api/tags``    the one installed model.
* ``GET /api/version`` ``{"version": "0.0.0-fake"}``.

Modes (``mode``), for ``/api/chat``:

======== ====================================================================
normal   stream ``answer`` in word-sized pieces, ``chunk_delay`` apart
slow     the same, ``slow_delay`` apart
stall    read the request, then send nothing (Ollama loading the model or
         reading the prompt); ends when the client closes, which is recorded
stall_after  stream ``stall_after_chunks`` pieces, then send nothing more
cut      stream ``cut_after_chunks`` pieces, then close without a last line
404      answer 404 ``{"error": "model ... not found"}``, as Ollama does
down     accept and close at once without answering (Ollama not there).
         Stopping the fake gives a refused connection instead
======== ====================================================================

``done_reason`` (default ``"stop"``) is what the last line says; ``"length"``
is how Ollama reports the ``num_predict`` cap.

Python use::

    with FakeOllama() as fake:           # free port on 127.0.0.1
        fake.mode = "stall"
        url = fake.url                   # http://127.0.0.1:<port>
        ...
        fake.requests                    # parsed JSON bodies of /api/chat
        fake.closed.wait(1)              # set when a stalled client hangs up

From a shell, with a control file the harness rewrites to change the mode::

    python tests/fake_ollama.py --port 8797 --control /path/ctl.json

The control file is JSON with any of the attributes below (``mode``,
``answer``, ``done_reason``, ``chunk_delay``, ...). It is read on every
request, so a change applies to the next one; a missing or unreadable file
leaves the current settings.
"""
from __future__ import annotations

import argparse
import json
import re
import select
import socket
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MODES = ("normal", "slow", "stall", "stall_after", "cut", "404", "down")

DEFAULT_MODEL = "qwen3:1.7b"
DEFAULT_ANSWER = (
    "Photosynthesis is how plants turn light into food. "
    "They take in carbon dioxide and water. "
    "Light gives them the energy to make sugar and oxygen."
)
FAKE_DIGEST = "f" * 64

# Settings a control file may change, with the type each must have.
_SETTABLE: dict[str, type | tuple[type, ...]] = {
    "mode": str,
    "answer": str,
    "done_reason": str,
    "model": str,
    "chunk_delay": (int, float),
    "slow_delay": (int, float),
    "first_delay": (int, float),
    "cut_after_chunks": int,
    "stall_after_chunks": int,
    "stall_limit": (int, float),
}


def pieces(text: str) -> list[str]:
    """Split ``text`` the way a tokenizer roughly would: each word with the
    whitespace in front of it. Joined back, the pieces are ``text`` again."""
    found = re.findall(r"\s*\S+|\s+$", text)
    return found or ([text] if text else [])


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class FakeOllama:
    """Fake Ollama on ``host:port`` (port 0 picks a free one), in a thread."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        control: str | Path | None = None,
    ) -> None:
        self.mode = "normal"
        self.answer = DEFAULT_ANSWER
        self.done_reason = "stop"
        self.model = DEFAULT_MODEL
        self.chunk_delay = 0.005
        self.slow_delay = 0.3
        self.first_delay = 0.0       # seconds before the first piece
        self.cut_after_chunks = 3
        self.stall_after_chunks = 2
        self.stall_limit = 3600.0    # a stall ends by itself after this long

        self.control = Path(control) if control else None
        self.requests: list[dict[str, Any]] = []   # /api/chat bodies, in order
        self.paths: list[str] = []                 # every request line's path
        self.loaded = False
        self.closed = threading.Event()            # a stalled client hung up
        self.closed_count = 0
        self._lock = threading.Lock()
        self._stopping = threading.Event()

        fake = self

        class _Handler(_ChatHandler):
            owner = fake

        self._server = ThreadingHTTPServer((host, port), _Handler)
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    # ---- lifecycle ----

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def url(self) -> str:
        host = self._server.server_address[0]
        return f"http://{host}:{self.port}"

    def start(self) -> FakeOllama:
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="fake-ollama", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stopping.set()
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> FakeOllama:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    # ---- helpers for tests ----

    def reset(self) -> None:
        """Forget recorded requests and closes; settings stay."""
        with self._lock:
            self.requests.clear()
            self.paths.clear()
            self.closed.clear()
            self.closed_count = 0

    def chat_requests(self) -> list[dict[str, Any]]:
        """Recorded ``/api/chat`` bodies that were questions, not warm-ups."""
        with self._lock:
            return [r for r in self.requests if r.get("messages")]

    # ---- internals ----

    def _read_control(self) -> None:
        if self.control is None:
            return
        try:
            data = json.loads(self.control.read_text("utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            kind = _SETTABLE.get(key)
            if kind is not None and isinstance(value, kind) and not isinstance(value, bool):
                setattr(self, key, value)

    def _record(self, path: str, body: dict[str, Any] | None) -> None:
        with self._lock:
            self.paths.append(path)
            if body is not None:
                self.requests.append(body)

    def _note_closed(self) -> None:
        with self._lock:
            self.closed_count += 1
        self.closed.set()


class _ChatHandler(BaseHTTPRequestHandler):
    owner: FakeOllama
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args: object) -> None:  # keep test output quiet
        pass

    # ---- plumbing ----

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _start_stream(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _chunk(self, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload) + "\n").encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def _end_stream(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _wait_for_close(self, limit: float) -> bool:
        """Send nothing until the client hangs up (True) or ``limit`` passes."""
        sock = self.connection
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline and not self.owner._stopping.is_set():
            readable, _, _ = select.select([sock], [], [], 0.02)
            if not readable:
                continue
            try:
                data = sock.recv(1, socket.MSG_PEEK)
            except OSError:
                data = b""
            if not data:
                self.owner._note_closed()
                return True
            sock.recv(len(data))  # discard anything else the client sends
        return False

    def _sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.owner._stopping.wait(seconds)

    # ---- routes ----

    def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
        fake = self.owner
        fake._read_control()
        fake._record(self.path, None)
        if fake.mode == "down":
            self.close_connection = True
            return
        if self.path == "/api/version":
            self._json(200, {"version": "0.0.0-fake"})
        elif self.path == "/api/ps":
            models = []
            if fake.loaded:
                models.append({
                    "name": fake.model, "model": fake.model, "size": 1,
                    "digest": FAKE_DIGEST, "expires_at": "2318-01-01T00:00:00Z",
                    "size_vram": 0,
                })
            self._json(200, {"models": models})
        elif self.path == "/api/tags":
            self._json(200, {"models": [
                {"name": fake.model, "model": fake.model, "size": 1,
                 "digest": FAKE_DIGEST, "modified_at": _now_iso()},
            ]})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        fake = self.owner
        fake._read_control()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"_unparsed": raw.decode("utf-8", "replace")}
        if self.path != "/api/chat":
            fake._record(self.path, None)
            self._json(404, {"error": "not found"})
            return
        fake._record(self.path, body)

        mode = fake.mode
        if mode == "down":
            self.close_connection = True
            return
        if mode == "404":
            name = body.get("model", fake.model)
            self._json(404, {"error": f'model "{name}" not found, try pulling it first'})
            return
        if mode == "stall":
            self._wait_for_close(fake.stall_limit)
            self.close_connection = True
            return

        model = body.get("model", fake.model)
        started = time.perf_counter()
        if not body.get("messages"):
            # Warm-up: Ollama loads the model and answers with one line.
            fake.loaded = True
            self._start_stream()
            self._chunk({
                "model": model, "created_at": _now_iso(),
                "message": {"role": "assistant", "content": ""},
                "done_reason": "load", "done": True,
            })
            self._end_stream()
            return

        fake.loaded = True
        parts = pieces(fake.answer)
        delay = fake.slow_delay if mode == "slow" else fake.chunk_delay
        self._sleep(fake.first_delay)
        self._start_stream()
        try:
            for n, piece in enumerate(parts):
                if mode == "cut" and n >= fake.cut_after_chunks:
                    # Close mid-stream, without the zero-length chunk: what an
                    # Ollama crash or an out-of-memory kill looks like.
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if mode == "stall_after" and n >= fake.stall_after_chunks:
                    self._wait_for_close(fake.stall_limit)
                    self.close_connection = True
                    return
                self._chunk({
                    "model": model, "created_at": _now_iso(),
                    "message": {"role": "assistant", "content": piece},
                    "done": False,
                })
                self._sleep(delay)
            elapsed = int((time.perf_counter() - started) * 1e9)
            prompt_chars = sum(len(str(m.get("content", ""))) for m in body["messages"])
            self._chunk({
                "model": model, "created_at": _now_iso(),
                "message": {"role": "assistant", "content": ""},
                "done_reason": fake.done_reason, "done": True,
                "total_duration": elapsed + 1_000_000,
                "load_duration": 1_000_000,
                "prompt_eval_count": max(1, prompt_chars // 3),
                "prompt_eval_duration": 2_000_000,
                "eval_count": len(parts),
                "eval_duration": max(1, elapsed),
            })
            self._end_stream()
        except (BrokenPipeError, ConnectionResetError):
            # The client cut the connection (Stop): Ollama stops generating.
            fake._note_closed()
            self.close_connection = True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake Ollama for rsc-host tests")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8797)
    parser.add_argument("--control", help="JSON file read on every request")
    parser.add_argument("--mode", choices=MODES, default="normal")
    args = parser.parse_args(argv)

    fake = FakeOllama(args.host, args.port, control=args.control)
    fake.mode = args.mode
    print(f"fake ollama on {fake.url} (mode {fake.mode})", flush=True)
    try:
        fake._server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        fake._stopping.set()
        fake._server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

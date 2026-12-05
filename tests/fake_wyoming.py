"""Stand-ins for the two speech services, speaking real Wyoming on real sockets.

Used by the host's voice tests and by the console's end-to-end test
(``../console/tests/e2e``), which imports or runs them from here. Built on the
``wyoming`` package, the same one the host and the real services use.

* :class:`FakeStt` stands in for ``rsc-stt``: takes the audio, answers ``text``.
* :class:`FakeTts` stands in for ``rsc-tts``: answers every ``synthesize`` with
  a quiet tone of ``seconds``, 22,050 Hz mono 16-bit (what Piper's Amy voice
  makes). ``rate`` and ``channels`` change that; the second channel of a stereo
  tone is the first one's negative.

Both answer ``describe`` with a name and a version. Modes (``mode``):

====== ======================================================================
normal answer at once
slow   answer after ``delay`` seconds
stall  read the request, then send nothing; ends when the client hangs up
fail   answer with a Wyoming ``error`` event
cut    close the connection in the middle of the answer
down   accept and close at once, also for ``describe`` (the service isn't
       there). Stopping the fake gives a refused connection instead
====== ======================================================================

Python use::

    with FakeStt() as stt, FakeTts() as tts:   # free ports on 127.0.0.1
        stt.text = "What is photosynthesis?"
        stt.uri                                # tcp://127.0.0.1:<port>
        ...
        stt.requests     # one dict per recording: pcm, rate, width, channels, at
        tts.requests     # one dict per sentence: text, at
        tts.stop(); tts.start()                # gone, then back on the same port

From a shell, with a control file the harness rewrites to change the behaviour::

    python tests/fake_wyoming.py --stt-port 8796 --tts-port 8795 \\
        --control /path/ctl.json --requests /path/requests.jsonl

The control file is JSON, ``{"stt": {"text": "Hello?", "mode": "normal"},
"tts": {"seconds": 2.0}}``. It is read on every request, so a change applies to
the next one; a missing or unreadable file leaves the current settings. With
``--requests``, each request is also written there as one JSON line:
``{"service": "stt", "audio_s": 2.1, "rate": 16000}`` or
``{"service": "tts", "text": "..."}``.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import struct
import threading
import time
from pathlib import Path
from typing import Any

from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event, async_read_event, async_write_event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info, TtsProgram, TtsVoice
from wyoming.tts import Synthesize

MODES = ("normal", "slow", "stall", "fail", "cut", "down")

DEFAULT_TEXT = "What is photosynthesis?"
TTS_RATE = 22050
_ATTRIBUTION = Attribution(name="rsc-host tests", url="https://example.invalid")


class _FakeService:
    """A Wyoming server on ``host:port`` (port 0 picks a free one, kept across
    :meth:`stop` and :meth:`start`), on its own event loop in a thread."""

    kind = ""
    #: Settings a control file may change, with the types each may have.
    settable: dict[str, type | tuple[type, ...]] = {
        "mode": str, "delay": (int, float), "name": str, "version": str,
    }

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        control: str | Path | None = None,
        requests_file: str | Path | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.mode = "normal"
        self.delay = 1.0
        self.name = f"fake-{self.kind}"
        self.version = "0.0.0"
        self.control = Path(control) if control else None
        self.requests_file = Path(requests_file) if requests_file else None
        self.requests: list[dict[str, Any]] = []
        self.describes = 0
        self.closed = threading.Event()   # a stalled client hung up
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping: asyncio.Event | None = None

    @property
    def uri(self) -> str:
        return f"tcp://{self.host}:{self.port}"

    # ---- lifecycle ----

    def start(self) -> _FakeService:
        if self._thread is not None:
            return self
        ready = threading.Event()
        failed: list[BaseException] = []

        def _main() -> None:
            try:
                asyncio.run(self._serve(ready))
            except OSError as exc:
                failed.append(exc)
                ready.set()

        self._thread = threading.Thread(target=_main, daemon=True, name=f"fake-{self.kind}")
        self._thread.start()
        ready.wait(5.0)
        if failed:
            self._thread = None
            raise failed[0]
        return self

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None or self._loop is None or self._stopping is None:
            return
        self._loop.call_soon_threadsafe(self._stopping.set)
        thread.join(5.0)

    def __enter__(self):  # noqa: ANN204
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def wait(self) -> None:
        """Block until the server ends (the command line)."""
        while self._thread is not None and self._thread.is_alive():
            self._thread.join(0.5)

    async def _serve(self, ready: threading.Event) -> None:
        self._loop = asyncio.get_running_loop()
        self._stopping = asyncio.Event()
        tasks: set[asyncio.Task[None]] = set()

        async def _client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            assert task is not None
            tasks.add(task)
            try:
                await self._connection(reader, writer)
            except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
                pass
            finally:
                tasks.discard(task)
                writer.close()

        server = await asyncio.start_server(_client, self.host, self.port)
        self.port = int(server.sockets[0].getsockname()[1])
        ready.set()
        await self._stopping.wait()
        server.close()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ---- one connection ----

    async def _connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._read_control()
        if self.mode == "down":
            return
        state: dict[str, Any] = {}
        while True:
            event = await async_read_event(reader)
            if event is None:
                return
            self._read_control()
            if self.mode == "down":
                return
            if Describe.is_type(event.type):
                self.describes += 1
                await async_write_event(self._info().event(), writer)
            elif not await self._request(event, state, reader, writer):
                return

    async def _behave(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> bool:
        """The modes that come before an answer. True when one should be sent."""
        if self.mode == "slow":
            await asyncio.sleep(self.delay)
        elif self.mode == "stall":
            while await reader.read(65536):
                pass
            self.closed.set()
            return False
        elif self.mode == "fail":
            await async_write_event(
                Error(text="fake failure", code="fake-failure").event(), writer
            )
            return False
        return True

    async def _request(
        self, event: Event, state: dict[str, Any],
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> bool:
        raise NotImplementedError

    def _info(self) -> Info:
        raise NotImplementedError

    # ---- control and records ----

    def _read_control(self) -> None:
        if self.control is None:
            return
        try:
            wanted = json.loads(self.control.read_text("utf-8")).get(self.kind, {})
        except (OSError, ValueError, AttributeError):
            return
        if not isinstance(wanted, dict):
            return
        for key, value in wanted.items():
            types = self.settable.get(key)
            if types is None or not isinstance(value, types) or isinstance(value, bool):
                continue
            if key == "mode" and value not in MODES:
                continue
            setattr(self, key, value)

    def _record(self, request: dict[str, Any], line: dict[str, Any]) -> None:
        self.requests.append({"at": time.monotonic(), **request})
        if self.requests_file is not None:
            with open(self.requests_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"service": self.kind, **line}) + "\n")


class FakeStt(_FakeService):
    """Answers every recording with ``text``."""

    kind = "stt"
    settable = {**_FakeService.settable, "text": str}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.text = DEFAULT_TEXT

    def _info(self) -> Info:
        model = AsrModel(
            name="fake-model", attribution=_ATTRIBUTION, installed=True,
            description=None, version=self.version, languages=["en"],
        )
        return Info(asr=[AsrProgram(
            name=self.name, attribution=_ATTRIBUTION, installed=True,
            description=None, version=self.version, models=[model],
        )])

    async def _request(
        self, event: Event, state: dict[str, Any],
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> bool:
        if AudioStart.is_type(event.type):
            state["start"] = AudioStart.from_event(event)
            state["pcm"] = bytearray()
        elif AudioChunk.is_type(event.type):
            state.setdefault("pcm", bytearray()).extend(AudioChunk.from_event(event).audio)
        elif AudioStop.is_type(event.type):
            start, pcm = state.get("start"), bytes(state.get("pcm", b""))
            rate = start.rate if start else 0
            width = start.width if start else 0
            channels = start.channels if start else 0
            frame = rate * width * channels
            self._record(
                {"pcm": pcm, "rate": rate, "width": width, "channels": channels},
                {"audio_s": round(len(pcm) / frame, 3) if frame else None, "rate": rate},
            )
            if not await self._behave(reader, writer):
                return False
            if self.mode == "cut":
                return False
            await async_write_event(Transcript(text=self.text).event(), writer)
        return True


class FakeTts(_FakeService):
    """Answers every sentence with a tone of ``seconds``."""

    kind = "tts"
    settable = {**_FakeService.settable, "seconds": (int, float)}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.seconds = 0.2
        self.rate = TTS_RATE
        self.channels = 1

    def _info(self) -> Info:
        voice = TtsVoice(
            name="fake-voice", attribution=_ATTRIBUTION, installed=True,
            description=None, version=self.version, languages=["en"],
        )
        return Info(tts=[TtsProgram(
            name=self.name, attribution=_ATTRIBUTION, installed=True,
            description=None, version=self.version, voices=[voice],
        )])

    async def _request(
        self, event: Event, state: dict[str, Any],
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> bool:
        if not Synthesize.is_type(event.type):
            return True
        text = Synthesize.from_event(event).text
        self._record({"text": text}, {"text": text})
        if not await self._behave(reader, writer):
            return False
        pcm = tone(self.seconds, rate=self.rate)
        if self.channels == 2:
            mono = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            both = [v for n in mono for v in (n, -n)]
            pcm = struct.pack(f"<{len(both)}h", *both)
        form = {"rate": self.rate, "width": 2, "channels": self.channels}
        await async_write_event(AudioStart(**form).event(), writer)
        for at in range(0, len(pcm), 4096):
            await async_write_event(
                AudioChunk(audio=pcm[at:at + 4096], **form).event(), writer
            )
            if self.mode == "cut":
                return False
        await async_write_event(AudioStop().event(), writer)
        return True


def tone(seconds: float, *, rate: int = TTS_RATE, hz: float = 220.0, level: int = 3000) -> bytes:
    """A steady tone, 16-bit mono."""
    count = int(rate * seconds)
    step = 2 * math.pi * hz / rate
    return struct.pack(f"<{count}h", *(int(level * math.sin(step * n)) for n in range(count)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake speech services for rsc-host tests")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--stt-port", type=int, default=8796)
    parser.add_argument("--tts-port", type=int, default=8795)
    parser.add_argument("--control", help="JSON file read on every request")
    parser.add_argument("--requests", help="file each request is added to, as a JSON line")
    args = parser.parse_args(argv)

    common = {"control": args.control, "requests_file": args.requests}
    stt = FakeStt(args.host, args.stt_port, **common)
    tts = FakeTts(args.host, args.tts_port, **common)
    with stt, tts:
        print(f"fake speech to text on {stt.uri}, text to speech on {tts.uri}", flush=True)
        with contextlib.suppress(KeyboardInterrupt):
            stt.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

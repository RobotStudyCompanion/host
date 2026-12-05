#!/usr/bin/env python3
"""rsc-stt: whisper.cpp behind Wyoming (SE5).

Takes a recording over Wyoming, hands it to whisper.cpp's own ``whisper-server``
(DT3), and answers with the text. ``whisper-server`` runs as this program's
child (DT9): started here, started again if it dies, stopped with us. It keeps
the model loaded, so no question waits for that.

Needs only Python and the ``wyoming`` package. See README.md.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import signal
import urllib.request
import uuid
import wave
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from wyoming.asr import Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.event import Event
from wyoming.info import AsrModel, AsrProgram, Attribution, Describe, Info
from wyoming.server import AsyncEventHandler, AsyncTcpServer

log = logging.getLogger("rsc-stt")

ANSWER_S = 30.0          # as long as the host waits
RESTART_S = 1.0
#: 60 s at 16 kHz. The host sends 15 s; a stuck client must not fill the memory.
MAX_AUDIO_BYTES = 60 * 16000 * 2
#: Whisper writes sounds as [BLANK_AUDIO] or (wind blowing). Not words (Kevin, 2 Dec).
SOUND_LABEL = re.compile(r"\[[^\]]*\]|\([^)]*\)")

WHISPER = Attribution(name="whisper.cpp", url="https://github.com/ggml-org/whisper.cpp")


def clean(text: str) -> str:
    return " ".join(SOUND_LABEL.sub(" ", text).split())


def wav(pcm: bytes, start: AudioStart) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(start.channels)
        w.setsampwidth(start.width)
        w.setframerate(start.rate)
        w.writeframes(pcm)
    return out.getvalue()


def ask_whisper(url: str, sound: bytes) -> str:
    """Send one recording to whisper-server. Blocking; runs on a thread."""
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="response_format"\r\n\r\njson\r\n'
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="question.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode() + sound + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(
        f"{url}/inference", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(request, timeout=ANSWER_S) as answer:
        return clean(str(json.load(answer)["text"]))


class Whisper:
    """The whisper-server child process."""

    def __init__(self, command: list[str], host: str, port: int) -> None:
        self.command, self.host, self.port = command, host, port
        self.url = f"http://{host}:{port}"
        self._process: asyncio.subprocess.Process | None = None

    async def keep_running(self) -> None:
        while True:
            try:
                self._process = await asyncio.create_subprocess_exec(*self.command)
                log.info("whisper-server started (pid %d)", self._process.pid)
                code = await self._process.wait()
                log.warning("whisper-server ended (%s); starting it again", code)
            except OSError as exc:
                log.error("whisper-server could not be started: %s", exc)
            await asyncio.sleep(RESTART_S)

    async def stop(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3.0)
        except TimeoutError:
            process.kill()
            await process.wait()

    async def answers(self) -> bool:
        """Whether it accepts connections: it does once its model is loaded."""
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), 0.3
            )
        except (OSError, TimeoutError):
            return False
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return True


class Handler(AsyncEventHandler):
    def __init__(
        self, whisper: Whisper, program: AsrProgram,
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        super().__init__(reader, writer)
        self.whisper, self.program = whisper, program
        self.start: AudioStart | None = None
        self.pcm = bytearray()

    async def handle_event(self, event: Event) -> bool:
        if Describe.is_type(event.type):
            # Not ready: no program, which the host reads as "not running".
            ready = await self.whisper.answers()
            await self.write_event(Info(asr=[self.program] if ready else []).event())
        elif AudioStart.is_type(event.type):
            self.start, self.pcm = AudioStart.from_event(event), bytearray()
        elif AudioChunk.is_type(event.type):
            self.pcm.extend(AudioChunk.from_event(event).audio)
            if len(self.pcm) > MAX_AUDIO_BYTES:
                return await self._fail("recording too long")
        elif AudioStop.is_type(event.type):
            return await self._transcribe()
        return True

    async def _transcribe(self) -> bool:
        if self.start is None:
            return await self._fail("no audio-start")
        sound, self.pcm = wav(bytes(self.pcm), self.start), bytearray()
        try:
            text = await asyncio.to_thread(ask_whisper, self.whisper.url, sound)
        except Exception as exc:
            log.warning("whisper-server: %s", exc)
            return await self._fail(f"whisper-server: {exc}")
        await self.write_event(Transcript(text=text).event())
        return True

    async def _fail(self, text: str) -> bool:
        await self.write_event(Error(text=text, code="whisper-server").event())
        return False


async def serve(args: argparse.Namespace) -> None:
    parts = urlparse(args.whisper_url)
    whisper = Whisper(
        [
            args.whisper_server, "--model", args.model,
            "--host", parts.hostname, "--port", str(parts.port),
            "--language", "en", "--threads", str(args.threads),
        ],
        parts.hostname, parts.port,
    )
    model = Path(args.model).stem.removeprefix("ggml-")
    program = AsrProgram(
        name="whisper.cpp", attribution=WHISPER, installed=True,
        description=None, version=args.engine_version,
        models=[AsrModel(
            name=model, attribution=WHISPER, installed=True, description=None,
            version=None, languages=["en"],
        )],
    )
    own = urlparse(args.uri)
    server = AsyncTcpServer(own.hostname, own.port)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    child = asyncio.create_task(whisper.keep_running())
    try:
        await server.start(partial(Handler, whisper, program))
        log.info("listening on %s (model %s)", args.uri, model)
        await stop.wait()
    finally:
        child.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await child
        await whisper.stop()
        await server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="whisper.cpp behind Wyoming, for rsc-host")
    parser.add_argument("--whisper-server", required=True, help="whisper.cpp's whisper-server")
    parser.add_argument("--model", required=True, help="ggml model file, such as ggml-tiny.en.bin")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--uri", default="tcp://127.0.0.1:10300", help="where we listen")
    parser.add_argument("--whisper-url", default="http://127.0.0.1:10301",
                        help="where whisper-server listens")
    parser.add_argument("--engine-version", default=os.environ.get("WHISPER_CPP_VERSION"),
                        help="whisper.cpp's version, for the research log")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()

"""``services/wyoming_whisper_cpp``: the real program, with a fake whisper-server
as its child, asked by the host's own client."""
from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
import wave
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from rsc_host.voice.service import SpeechServiceError
from rsc_host.voice.stt import Stt
from tests.fake_wyoming import tone

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "services" / "wyoming_whisper_cpp" / "server.py"
CHILD = ROOT / "tests" / "fake_whisper_server.py"
SOUND = tone(1.0, rate=16000)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class Service:
    def __init__(self, folder: Path) -> None:
        self.text = folder / "text"
        self.text.write_text("What is photosynthesis?")
        # The child by way of a script, so that it runs on this Python.
        child = folder / "whisper-server"
        child.write_text(f"#!/bin/sh\nexec {sys.executable} {CHILD} \"$@\"\n")
        child.chmod(0o755)
        self.port, self.whisper_port = _free_port(), _free_port()
        self.stt = Stt(f"tcp://127.0.0.1:{self.port}")
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER), "--whisper-server", str(child),
             "--model", "/models/ggml-tiny.en.bin",
             "--uri", self.stt.uri, "--whisper-url", f"http://127.0.0.1:{self.whisper_port}"],
            env={**os.environ, "FAKE_WHISPER_TEXT": str(self.text),
                 "WHISPER_CPP_VERSION": "1.2.3"},
        )

    @property
    def child_pid(self) -> int:
        return int(Path(f"{self.text}.pid").read_text())

    async def ready(self, want: bool = True, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while await self.stt.describe() is not want:
            assert time.monotonic() < deadline, f"ready never became {want}"
            await asyncio.sleep(0.05)


@pytest.fixture
async def service(tmp_path) -> AsyncIterator[Service]:
    s = Service(tmp_path)
    try:
        await s.ready()
        yield s
    finally:
        s.process.terminate()
        s.process.wait(8)


async def test_text_comes_back(service) -> None:
    assert (service.stt.name, service.stt.version) == ("whisper.cpp", "1.2.3")
    assert await service.stt.transcribe(SOUND) == "What is photosynthesis?"
    with wave.open(f"{service.text}.wav") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.readframes(w.getnframes()) == SOUND


@pytest.mark.parametrize(("raw", "text"), [
    (" What is\n photosynthesis?\n", "What is photosynthesis?"),
    ("[BLANK_AUDIO]", ""),
    (" (wind blowing) [Music]\n", ""),
    ("What (cough) is light?", "What is light?"),
])
async def test_sound_labels_are_removed(service, raw, text) -> None:
    service.text.write_text(raw)
    assert await service.stt.transcribe(SOUND) == text


async def test_whisper_server_dies_then_is_started_again(service) -> None:
    first = service.child_pid
    service.text.write_text("die")
    started = time.monotonic()
    with pytest.raises(SpeechServiceError, match="whisper-server"):
        await service.stt.transcribe(SOUND)
    assert time.monotonic() - started < 2.0   # an error, not a hang
    service.text.write_text("Back.")
    await service.ready(False, 2.0)           # down is "not ready"
    await service.ready()
    assert service.child_pid != first
    assert await service.stt.transcribe(SOUND) == "Back."


async def test_other_clients_are_served_while_it_works(service) -> None:
    service.text.write_text("hang")
    stuck = asyncio.create_task(service.stt.transcribe(SOUND))
    await asyncio.sleep(0.3)
    started = time.monotonic()
    assert await service.stt.describe()
    assert time.monotonic() - started < 0.5
    stuck.cancel()
    os.kill(service.child_pid, signal.SIGKILL)


async def test_stopping_it_stops_the_child(service) -> None:
    child = service.child_pid
    service.process.terminate()
    service.process.wait(8)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


async def test_no_whisper_server_at_all(tmp_path) -> None:
    process = subprocess.Popen(
        [sys.executable, str(SERVER), "--whisper-server", "/nowhere/whisper-server",
         "--model", "m.bin", "--uri", f"tcp://127.0.0.1:{(port := _free_port())}",
         "--whisper-url", f"http://127.0.0.1:{_free_port()}"],
    )
    try:
        stt = Stt(f"tcp://127.0.0.1:{port}")
        deadline = time.monotonic() + 8
        while True:   # wait until it listens
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.05)
        assert await stt.describe() is False
        with pytest.raises(SpeechServiceError):
            await stt.transcribe(SOUND)
    finally:
        process.terminate()
        process.wait(8)

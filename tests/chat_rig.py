"""A test rig for chat: settings, research, robot state and chat on a fresh
dispatcher and bus, talking to :class:`tests.fake_ollama.FakeOllama`.

No ``setup()`` (no peripherals), so no 1.7 s panel probe per test; the tests
that need the power path or the whole daemon build those themselves.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rsc_host.chat import ChatServices, start_services
from rsc_host.config import ChatSettings, VoiceSettings
from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.protocol import Ack, Cmd, Event
from rsc_host.routines import Onboarding, Waiting
from rsc_host.state import StateStore
from rsc_host.voice import VoiceIO
from tests.fake_ollama import FakeOllama

MODEL = "qwen3:1.7b"

#: Nothing listens on port 9, so a test never finds a real service by chance.
NO_SPEECH_SERVICES = VoiceSettings(stt_uri="tcp://127.0.0.1:9", tts_uri="tcp://127.0.0.1:9")


class Rig:
    def __init__(
        self,
        directory: Path,
        fake: FakeOllama | None,
        *,
        startup_count: int | None = 7,
        url: str | None = None,
        state: StateStore | None = None,
        dispatcher: Dispatcher | None = None,
        bus: EventBus | None = None,
        voice_settings: VoiceSettings | None = None,
        voice_io: VoiceIO | None = None,
        waiting: Waiting | None = None,
        onboarding: Onboarding | None = None,
    ) -> None:
        self.directory = directory
        self.fake = fake
        self.url = url or (fake.url if fake else "http://127.0.0.1:9")
        self.startup_count = startup_count
        self.state = state or StateStore(directory)
        self.dispatcher = dispatcher or Dispatcher()
        self.bus = bus or EventBus()
        self.voice_settings = voice_settings or NO_SPEECH_SERVICES
        self.voice_io = voice_io
        self.waiting = waiting
        self.onboarding = onboarding
        self.events: list[Event] = []
        self._new = asyncio.Event()
        self._collector: asyncio.Task[None] | None = None
        self.services: ChatServices | None = None

    # ---- lifecycle ----

    async def start(self, *, wait_ready: bool = True) -> Rig:
        ready = asyncio.Event()

        async def _collect() -> None:
            async with self.bus.subscribe() as queue:
                ready.set()
                while True:
                    self.events.append(await queue.get())
                    self._new.set()

        self._collector = asyncio.get_running_loop().create_task(_collect())
        await ready.wait()
        self.services = await start_services(
            self.dispatcher, self.bus, self.state,
            chat_settings=ChatSettings(ollama_url=self.url, model=MODEL),
            startup_count=self.startup_count,
            voice_settings=self.voice_settings,
            voice_io=self.voice_io,
            waiting=self.waiting,
            onboarding=self.onboarding,
        )
        if wait_ready:
            await self.until(lambda: self.chat.llm_ready, 5.0)
        return self

    async def stop(self) -> None:
        if self.services is not None:
            await self.services.stop()
        if self._collector is not None:
            self._collector.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._collector

    @property
    def chat(self):  # noqa: ANN201
        assert self.services is not None
        return self.services.chat

    @property
    def research(self):  # noqa: ANN201
        assert self.services is not None
        return self.services.research

    # ---- waiting ----

    async def until(self, pred: Callable[[], Any], timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not pred():
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise AssertionError("condition never became true")
            self._new.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._new.wait(), min(remaining, 0.02))

    def of(self, topic: str, turn_id: str | None = None) -> list[dict[str, Any]]:
        return [
            e.data for e in self.events
            if e.topic == topic and (turn_id is None or e.data.get("turn_id") == turn_id)
        ]

    async def done(self, turn_id: str, timeout: float = 5.0) -> dict[str, Any]:
        def _settled() -> bool:
            # chat.done, then robot.state idle, then chat.updated for this turn.
            for n, e in enumerate(self.events):
                if e.topic == "chat.done" and e.data.get("turn_id") == turn_id:
                    return any(x.topic == "chat.updated" for x in self.events[n:])
            return False

        await self.until(_settled, timeout)
        return self.of("chat.done", turn_id)[0]

    # ---- commands ----

    async def cmd(self, verb: str, **args: Any) -> Ack:
        return await self.dispatcher.dispatch(Cmd(id="t", verb=verb, args=args))

    async def ok(self, verb: str, **args: Any) -> dict[str, Any]:
        ack = await self.cmd(verb, **args)
        assert ack.ok, f"{verb} failed: {ack.code} {ack.message}"
        return ack.result or {}

    async def send(self, text: str = "What is photosynthesis?", **args: Any) -> dict[str, Any]:
        return await self.ok("chat.send", text=text, **args)

    async def log_lines(self) -> list[dict[str, Any]]:
        await self.research.writer.drain()
        logs = self.directory / "logs"
        lines: list[dict[str, Any]] = []
        for path in sorted(logs.glob("*.jsonl")) if logs.exists() else []:
            lines.extend(json.loads(raw) for raw in path.read_text().splitlines() if raw)
        return lines

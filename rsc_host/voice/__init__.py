"""Voice (step 6): the robot's ears and mouth.

:class:`Voice` holds what a voice turn needs: the hardware it uses
(:class:`VoiceIO`) and the two speech services. It asks each service what it is
when the host starts and again every :data:`CHECK_S` for as long as the host
runs (DT5); chat asks speech to text once more at every press. The turn itself
is :mod:`rsc_host.chat.service`'s.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rsc_host.config import AudioSettings, VoiceSettings
from rsc_host.hal.base import AudioBackend
from rsc_host.peripherals.audio import Audio
from rsc_host.peripherals.button_led import ButtonLed
from rsc_host.voice.listen import Listener
from rsc_host.voice.speaker import Speaker, SpeakerHooks
from rsc_host.voice.stt import Stt
from rsc_host.voice.tts import Tts

if TYPE_CHECKING:
    from rsc_host.peripherals.registry import Peripherals

log = logging.getLogger(__name__)

CHECK_S = 30.0
PRESS_CHECK_S = 0.5


@dataclass
class VoiceIO:
    """The hardware a voice turn uses."""

    audio: Audio
    backend: AudioBackend
    button_led: ButtonLed
    set_mic_mute: Callable[[bool], Awaitable[dict]]
    #: What the robot's speech is converted to (VC1): the sound card's own rate.
    playback_rate: int = AudioSettings().device_rate

    @classmethod
    def of(cls, peripherals: Peripherals, audio: AudioSettings | None = None) -> VoiceIO:
        assert peripherals.set_mic_mute is not None
        return cls(
            audio=peripherals.audio, backend=peripherals.audio_backend,
            button_led=peripherals.button_led, set_mic_mute=peripherals.set_mic_mute,
            playback_rate=(audio or AudioSettings()).device_rate,
        )


class Voice:
    def __init__(
        self, io: VoiceIO | None, settings: VoiceSettings, *, check_s: float = CHECK_S
    ) -> None:
        self.io = io
        self.settings = settings
        self.check_s = check_s
        self.stt = Stt(settings.stt_uri)
        rate = io.playback_rate if io is not None else AudioSettings().device_rate
        self.tts = Tts(settings.tts_uri, rate)
        #: While true the services are left alone: one of them may be working.
        self.busy: Callable[[], bool] = lambda: False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._check_loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def check(self) -> None:
        await asyncio.gather(self.stt.describe(), self.tts.describe())

    async def _check_loop(self) -> None:
        while True:
            if not self.busy():
                await self.check()
            await asyncio.sleep(self.check_s)

    def status(self) -> dict[str, Any]:
        return {"stt": self.stt.status(), "tts": self.tts.status()}

    async def facts(self) -> dict[str, Any]:
        if not self.busy():
            await self.check()
        return {"stt": self.stt.facts(), "tts": self.tts.facts()}

    # ---- for a turn ----

    def listener(self) -> Listener:
        assert self.io is not None
        return Listener(self.io.audio, self.settings.listen_max_s)

    def speaker(self, hooks: SpeakerHooks) -> Speaker:
        assert self.io is not None
        return Speaker(self.io.audio, self.tts, hooks)

    async def unmute_mic(self) -> bool:
        """V8: True if it was muted."""
        assert self.io is not None
        if not (await self.io.backend.get_mic_mute()).get("mic_muted"):
            return False
        await self.io.set_mic_mute(False)
        return True

    async def speaker_muted(self) -> bool:
        assert self.io is not None
        return bool((await self.io.backend.get_volume()).get("muted"))

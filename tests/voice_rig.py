"""A test rig for voice: the chat rig plus the hardware a voice turn uses (fake
microphone, speaker, button and button light) and the two fake speech services.

Like the chat rig, no ``setup()``: no 1.7 s panel probe per test. Frames are fed
faster than real time; the listener times sounds by the recording.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np

from rsc_host.config import VoiceSettings
from rsc_host.events import EventBus
from rsc_host.hal.fake import FakeAudio, FakeGpioInput, FakeGpioPwm
from rsc_host.hal.types import Edge
from rsc_host.peripherals.audio import Audio
from rsc_host.peripherals.button import ArcadeButton
from rsc_host.peripherals.button_led import ButtonLed
from rsc_host.protocol import Event
from rsc_host.robot_state import SPEAKING
from rsc_host.voice import VoiceIO
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts

BUTTON_PIN, LED_PIN = 23, 24
RATE = 48000
FRAME = RATE // 50     # 20 ms
_rng = np.random.default_rng(6)


def room(seconds: float, level: float = 60.0) -> bytes:
    """Room noise, about -55 dBFS."""
    return _rng.normal(0, level, int(RATE * seconds)).astype("<i2").tobytes()


def speech(seconds: float, level: float = 5000.0) -> bytes:
    """Something as loud as a voice, about -20 dBFS."""
    t = np.arange(int(RATE * seconds)) / RATE
    return (level * np.sin(2 * np.pi * 220 * t)).astype("<i2").tobytes()


class FakeAudioWatch(FakeAudio):
    """Records any moment the microphone is open while the robot speaks."""

    robot: Any = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.overlaps: list[str] = []
        self.rates: list[int] = []

    async def start_capture(self, callback: Any) -> None:
        await super().start_capture(callback)
        self.rates.append(self.capture_config()["stream_rate"])
        if self.robot is not None and self.robot.state == SPEAKING:
            self.overlaps.append("capture opened while speaking")

    async def stream_pcm(self, pcm_chunks: Any, **kwargs: Any) -> None:
        if self.is_capturing() and self.robot is not None and self.robot.state == SPEAKING:
            self.overlaps.append("speech started with the microphone open")
        await super().stream_pcm(pcm_chunks, **kwargs)


class VoiceRig(Rig):
    def __init__(
        self, directory: Path, fake: FakeOllama, stt: FakeStt, tts: FakeTts,
        *, listen_max_s: float = 15.0, **kwargs: Any,
    ) -> None:
        bus = kwargs.pop("bus", None) or EventBus()
        self.stt, self.tts = stt, tts
        self.backend = FakeAudioWatch()
        self.pins, self.pwm = FakeGpioInput(), FakeGpioPwm()
        self.audio = Audio(self.backend, bus)
        self.led = ButtonLed(LED_PIN, self.pwm, bus)
        self.button = ArcadeButton(BUTTON_PIN, self.pins, bus)

        async def _set_mic_mute(muted: bool) -> dict:
            result = await self.backend.set_mic_mute(muted)
            await bus.publish(Event(topic="audio.mic_mute", source="host", data=dict(result)))
            return result

        super().__init__(
            directory, fake, bus=bus,
            voice_settings=VoiceSettings(
                stt_uri=stt.uri, tts_uri=tts.uri, listen_max_s=listen_max_s
            ),
            voice_io=VoiceIO(self.audio, self.backend, self.led, _set_mic_mute),
            **kwargs,
        )

    async def start(self, *, wait_ready: bool = True) -> VoiceRig:
        for part in (self.backend, self.pins, self.pwm):
            await part.start()
        await self.button.start()
        await super().start(wait_ready=wait_ready)
        self.backend.robot = self.robot
        return self

    async def stop(self) -> None:
        await super().stop()
        await self.audio.stop_capture()
        await self.audio.stop_play()
        await self.led.stop()

    @property
    def robot(self):  # noqa: ANN201
        assert self.services is not None
        return self.services.robot

    @property
    def voice(self):  # noqa: ANN201
        assert self.services is not None
        return self.services.voice

    # ---- doing ----

    def press(self) -> None:
        self.pins.trigger(BUTTON_PIN, Edge.RISING)

    def release(self) -> None:
        self.pins.trigger(BUTTON_PIN, Edge.FALLING)

    async def tap(self) -> None:
        """A short press."""
        self.press()
        await asyncio.sleep(0.03)   # past the button's debounce
        self.release()
        await asyncio.sleep(0.03)

    async def until_state(self, state: str, timeout: float = 5.0) -> None:
        await self.until(lambda: self.states()[-1:] == [state], timeout)

    async def until_listening(self) -> None:
        await self.until(lambda: self.robot.state == "listening" and self.audio.is_listening)

    async def feed(self, *parts: bytes) -> None:
        """Microphone sound, in 20 ms frames, while a capture is open."""
        data = b"".join(parts)
        for at in range(0, len(data), FRAME * 2):
            if not self.backend.is_capturing():
                return
            self.backend.emit_capture(data[at:at + FRAME * 2])
            await asyncio.sleep(0)

    async def ask(self, *, by: str = "button", **args: Any) -> str:
        """A whole spoken question, ended by silence; its turn id once heard."""
        if by == "button":
            await self.tap()
        else:
            await self.ok("chat.listen", **args)
        await self.until_listening()
        turn_id = self.robot.turn_id
        await self.feed(room(0.6), speech(1.0), room(1.3))
        await self.until(lambda: self.of("chat.listen.done", turn_id))
        return turn_id

    async def spoken(self, turn_id: str, timeout: float = 8.0) -> dict[str, Any]:
        """Wait for the turn's end; its ``robot_speech.done``."""
        await self.until(lambda: self.of("chat.done", turn_id), timeout)
        await self.until(
            lambda: not self.robot.busy and self.states()[-1:] == ["idle"], timeout
        )
        return (self.of("robot_speech.done", turn_id) or [{}])[0]

    # ---- seeing ----

    def states(self) -> list[str]:
        return [d["state"] for d in self.of("robot.state")]

    def topics(self, *wanted: str) -> list[str]:
        """Topics in order; ``robot.state`` with its state."""
        out = []
        for e in self.events:
            if e.topic in wanted:
                out.append(f"state:{e.data['state']}" if e.topic == "robot.state" else e.topic)
        return out

    def duties(self) -> list[float]:
        return list(self.pwm.get_duty_history(LED_PIN))

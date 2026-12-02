"""Text to speech: the Wyoming client for ``rsc-tts`` (SE1, SE6).

Every sound comes back at the speaker's own rate (VC1). Piper's Amy voice is
22,050 Hz, which crackles on the robot's sound card (WM8960) through ``plughw``;
the same sound at 48 kHz is clean.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import numpy as np
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error
from wyoming.tts import Synthesize

from rsc_host.voice.service import ANSWER_S, SpeechService, SpeechServiceError


@dataclass
class Sound:
    """One sentence's sound, 16-bit."""

    pcm: bytes
    rate: int
    channels: int

    @property
    def format(self) -> tuple[int, int]:
        return self.rate, self.channels


def to_rate(sound: Sound, rate: int) -> Sound:
    """The whole sound at ``rate``, channel by channel, by linear interpolation
    (clean in Kevin's test on the robot). Unchanged if it is at ``rate`` already."""
    if sound.rate == rate:
        return sound
    usable = len(sound.pcm) // (2 * sound.channels) * 2 * sound.channels
    samples = np.frombuffer(sound.pcm[:usable], dtype="<i2").reshape(-1, sound.channels)
    count = len(samples)
    if count == 0:
        return Sound(b"", rate, sound.channels)
    at = np.arange(round(count * rate / sound.rate)) * (sound.rate / rate)
    have = np.arange(count)
    out = np.empty((len(at), sound.channels), dtype="<i2")
    for channel in range(sound.channels):
        out[:, channel] = np.rint(np.interp(at, have, samples[:, channel]))
    return Sound(out.tobytes(), rate, sound.channels)


class Tts(SpeechService):
    kind = "tts"
    reason = "tts_unavailable"

    def __init__(self, uri: str, playback_rate: int) -> None:
        super().__init__(uri)
        self.playback_rate = playback_rate

    async def synthesize(self, text: str) -> Sound:
        try:
            async with asyncio.timeout(ANSWER_S):
                async with self.connection() as client:
                    await client.write_event(Synthesize(text=text).event())
                    start: AudioStart | None = None
                    pcm = bytearray()
                    while True:
                        event = await client.read_event()
                        if event is None:
                            raise SpeechServiceError("closed before the end of the sound")
                        if Error.is_type(event.type):
                            raise SpeechServiceError(Error.from_event(event).text)
                        if AudioStart.is_type(event.type):
                            start = start or AudioStart.from_event(event)
                        elif AudioChunk.is_type(event.type):
                            pcm.extend(AudioChunk.from_event(event).audio)
                        elif AudioStop.is_type(event.type):
                            break
            if start is None or start.width != 2 or start.channels not in (1, 2):
                raise SpeechServiceError(f"sound format not supported: {start}")
            sound = Sound(bytes(pcm), start.rate, start.channels)
            # Off the event loop: a long sentence takes a while on the Pi.
            sound = await asyncio.to_thread(to_rate, sound, self.playback_rate)
            self.ready, self.error = True, None
            return sound
        except SpeechServiceError:
            self.failed()
            raise
        except Exception as exc:
            self.failed()
            raise SpeechServiceError(f"{type(exc).__name__}: {exc}") from exc

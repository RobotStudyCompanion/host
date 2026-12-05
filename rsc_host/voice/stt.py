"""Speech to text: the Wyoming client for ``rsc-stt`` (SE1, SE6)."""
from __future__ import annotations

import asyncio

from wyoming.asr import Transcribe, Transcript
from wyoming.audio import AudioChunk, AudioStart, AudioStop
from wyoming.error import Error

from rsc_host.voice.listen import STT_RATE
from rsc_host.voice.service import ANSWER_S, SpeechService, SpeechServiceError

LANGUAGE = "en"
_CHUNK_BYTES = STT_RATE * 2 // 10   # 0.1 s


class Stt(SpeechService):
    kind = "asr"
    reason = "stt_unavailable"

    async def transcribe(self, pcm: bytes) -> str:
        """The words in a 16 kHz mono 16-bit recording, ``""`` for none."""
        try:
            async with asyncio.timeout(ANSWER_S):
                async with self.connection() as client:
                    form = {"rate": STT_RATE, "width": 2, "channels": 1}
                    await client.write_event(Transcribe(language=LANGUAGE).event())
                    await client.write_event(AudioStart(**form).event())
                    for at in range(0, len(pcm), _CHUNK_BYTES):
                        chunk = AudioChunk(audio=pcm[at:at + _CHUNK_BYTES], **form)
                        await client.write_event(chunk.event())
                    await client.write_event(AudioStop().event())
                    while True:
                        event = await client.read_event()
                        if event is None:
                            raise SpeechServiceError("closed before answering")
                        if Error.is_type(event.type):
                            raise SpeechServiceError(Error.from_event(event).text)
                        if Transcript.is_type(event.type):
                            return Transcript.from_event(event).text.strip()
        except SpeechServiceError:
            self.failed()
            raise
        except Exception as exc:
            self.failed()
            raise SpeechServiceError(f"{type(exc).__name__}: {exc}") from exc

"""One answer read aloud: one playback stream, sentence after sentence (V13).

Two tasks. The *maker* turns sentences into sound, one ahead: while one sentence
plays, the next one is made. The *player* opens the speaker when the first sound
is there and feeds it: each sound as it comes, and silence while the next is
being made, so the stream never runs dry. It ends when
:meth:`Audio.stream` returns, which is the real last sound.

Sound is fed only a little ahead of what has played (:data:`SOUND_LEAD_S`,
:data:`SILENCE_LEAD_S`). Unpaced, the pipe to the speaker would swallow seconds
of silence and every sentence would come that much late.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from rsc_host.peripherals.audio import Audio
from rsc_host.voice.service import SpeechServiceError
from rsc_host.voice.tts import Sound, Tts

log = logging.getLogger(__name__)

SOUND_LEAD_S = 0.5
SILENCE_LEAD_S = 0.25
CHUNK_S = 0.05


@dataclass
class _Sentence:
    index: int
    text: str
    synth_s: float
    ready_at: float               # time.perf_counter()
    sound: Sound
    waited_s: float | None = None


@dataclass
class SpeechResult:
    outcome: str                  # done | stopped | failed
    reason: str | None = None
    started: bool = False
    sentences: int = 0            # how many were played, in full or in part


@dataclass
class SpeakerHooks:
    """What the turn does along the way. None may raise."""

    #: Before the speaker opens: the state becomes ``speaking``.
    opening: Callable[[], Awaitable[None]]
    #: The first sound is going out.
    started: Callable[[], Awaitable[None]]
    #: One sentence's sound was made: index, characters, synth_s, waited_s
    #: (None if it was never played), ready_at.
    sentence: Callable[[int, int, float, float | None, float], None]
    #: The end, whatever happened.
    done: Callable[[SpeechResult], Awaitable[None]]


@dataclass
class Speaker:
    audio: Audio
    tts: Tts
    hooks: SpeakerHooks
    result: SpeechResult | None = None
    _texts: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    _sounds: list[_Sentence] = field(default_factory=list)
    _more: asyncio.Event = field(default_factory=asyncio.Event)
    _room: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    _all_made: bool = False
    _fed_all: bool = False
    _fail: str | None = None
    _stopped: bool = False
    _opened: bool = False
    _started: bool = False
    _played: int = 0
    _maker: asyncio.Task[None] | None = None
    _task: asyncio.Task[None] | None = None
    _over: asyncio.Event = field(default_factory=asyncio.Event)

    # ---- from the turn ----

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._maker = loop.create_task(self._make(), name="speech-maker")
        self._task = loop.create_task(self._run(), name="speech-player")

    def say(self, text: str) -> None:
        self._texts.put_nowait(text)

    def finish(self) -> None:
        """No more sentences are coming."""
        self._texts.put_nowait(None)

    async def stop(self) -> bool:
        """Silence now, mid-word (V14). True if it was speaking or about to."""
        if self._over.is_set():
            return False
        first, self._stopped = not self._stopped, True
        if self._maker is not None:
            self._maker.cancel()
        self._all_made = True
        self._more.set()
        if self._opened:
            await self.audio.stop_play()
        await self._over.wait()
        return first

    @property
    def over(self) -> bool:
        return self._over.is_set()

    async def wait(self) -> SpeechResult:
        await self._over.wait()
        assert self.result is not None
        return self.result

    # ---- the maker ----

    async def _make(self) -> None:
        index = 0
        form: tuple[int, int] | None = None
        try:
            while True:
                text = await self._texts.get()
                if text is None:
                    return
                await self._room.acquire()
                began = time.perf_counter()
                sound = await self.tts.synthesize(text)
                now = time.perf_counter()
                form = form or sound.format
                if sound.format != form:
                    raise SpeechServiceError(f"the sound format changed to {sound.format}")
                self._sounds.append(_Sentence(index, text, now - began, now, sound))
                index += 1
                self._more.set()
        except SpeechServiceError as exc:
            log.warning("text to speech failed: %s", exc)
            self._fail = self.tts.reason
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("text to speech failed")
            self._fail = self.tts.reason
        finally:
            self._all_made = True
            self._more.set()

    # ---- the player ----

    async def _next(self, timeout: float | None) -> _Sentence | None:
        """The next sound; None when there will be none, or on a timeout."""
        if not self._sounds and not self._all_made:
            self._more.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._more.wait(), timeout)
        if self._stopped or not self._sounds:
            return None
        self._room.release()
        return self._sounds.pop(0)

    async def _run(self) -> None:
        error: str | None = None
        try:
            first = await self._next(None)
            if first is not None:
                await self.hooks.opening()
                if not self._stopped:
                    self._opened = True
                    await self.audio.stream(
                        self._chunks(first),
                        samplerate=first.sound.rate,
                        channels=first.sound.channels,
                        preempt=True,
                        voice=True,
                    )
                    if not self._fed_all and not self._stopped:
                        error = "playback_failed"   # cut short by something else
        except Exception:
            log.exception("speech playback failed")
            error = "playback_failed"
        finally:
            if self._maker is not None:
                self._maker.cancel()
            for left in self._sounds:
                self._report(left)
            self._sounds.clear()
            if self._stopped:
                result = SpeechResult("stopped")
            elif error or self._fail:
                result = SpeechResult("failed", error or self._fail)
            else:
                result = SpeechResult("done")
            result.started, result.sentences = self._started, self._played
            self.result = result
            try:
                await self.hooks.done(result)
            except Exception:
                log.exception("end of speech could not be announced")
            finally:
                self._over.set()

    def _report(self, s: _Sentence) -> None:
        self.hooks.sentence(s.index, len(s.text), s.synth_s, s.waited_s, s.ready_at)

    async def _chunks(self, first: _Sentence) -> AsyncIterator[bytes]:
        rate, channels = first.sound.format
        second = rate * channels * 2
        step = int(rate * CHUNK_S) * channels * 2
        silence = bytes(step)
        sentence: _Sentence | None = first
        play_until = time.perf_counter()   # when all that was fed will have played
        while not self._stopped:
            now = time.perf_counter()
            play_until = max(play_until, now)
            if sentence is None:
                sentence = await self._next(max(0.0, play_until - now - SILENCE_LEAD_S))
                if sentence is None:
                    if self._all_made and not self._sounds:
                        self._fed_all = not self._stopped
                        return
                    if play_until - time.perf_counter() <= SILENCE_LEAD_S:
                        yield silence
                        play_until += len(silence) / second
                    continue
                now = time.perf_counter()
                play_until = max(play_until, now)
            sentence.waited_s = max(0.0, play_until - sentence.ready_at)
            self._report(sentence)
            self._played += 1
            if not self._started:
                self._started = True
                await self.hooks.started()
            pcm = sentence.sound.pcm
            sentence = None
            for at in range(0, len(pcm), step):
                ahead = play_until - time.perf_counter() - SOUND_LEAD_S
                if ahead > 0:
                    await asyncio.sleep(ahead)
                if self._stopped:
                    return
                chunk = pcm[at:at + step]
                yield chunk
                play_until = max(play_until, time.perf_counter()) + len(chunk) / second

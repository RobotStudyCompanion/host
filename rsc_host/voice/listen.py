"""Listening: the recording of one spoken question, and when it ends.

The microphone opens at :data:`RECORD_RATE` (V19). The first :data:`TRIM_S` are
dropped: the button's click and the microphone settling are in them (V3a).
:class:`Loudness` then compares short windows of sound with the room (V3b;
numbers: Kevin, 2 Dec):

* **The room's level** is the quieter half of the first :data:`ROOM_S` after the
  trim. It only ever goes down: if a quieter stretch comes, such as when the user
  was already talking at the start, the whole recording is judged again by it.
* **What isn't the room (F11).** The first recording after a start can begin
  with the sound card still silent. Measured, that would pin the room so low
  that the room's own noise counts as a voice, and the question never ends. So
  windows of pure zeros never count, and nothing counts until the sound has been
  above :data:`NO_EFFECT_DBFS` for :data:`START_S`. A room quieter than that is
  measured in the pauses instead, where it comes back.
* **A window is loud** when it is :data:`VOICE_DB` above the room, and at least
  :data:`FLOOR_DBFS`.
* **The user's voice starts** with :data:`START_S` of loud sound in a row, so a
  knock doesn't start it, and the question ends :data:`QUIET_S` after the last
  loud window.

The recording stays in memory and is dropped after transcription (V18).
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass

import numpy as np

from rsc_host.peripherals.audio import Audio

log = logging.getLogger(__name__)

RECORD_RATE = 48000
STT_RATE = 16000
FACTOR = RECORD_RATE // STT_RATE

TRIM_S = 0.3
ROOM_S = 0.2
QUIET_S = 1.0
START_S = 0.1
MIN_VOICE_S = 0.3
VOICE_DB = 9.0
FLOOR_DBFS = -50.0
#: A room quieter than this makes no difference: the floor decides then.
NO_EFFECT_DBFS = FLOOR_DBFS - VOICE_DB

WINDOW_S = 0.02
WINDOW = int(RECORD_RATE * WINDOW_S)
_ROOM_WINDOWS = round(ROOM_S / WINDOW_S)
_START_WINDOWS = round(START_S / WINDOW_S)
_SILENT_DBFS = -120.0

_TAPS = 97


def level_dbfs(samples: np.ndarray) -> float:
    rms = math.sqrt(float(np.mean(np.square(samples, dtype=np.float64))))
    return 20 * math.log10(rms / 32768) if rms > 0 else _SILENT_DBFS


class Loudness:
    """Judges the windows of a recording, in order. Knows nothing of audio
    devices: :meth:`add` takes a window's level and when it ended."""

    def __init__(self) -> None:
        self.room: float | None = None
        self.voice_started: float | None = None   # time the user started talking
        self.voice_ended: float | None = None     # time of their last sound
        self.loud_windows = 0
        self._levels: list[float] = []
        self._times: list[float] = []
        self._room_levels: list[float] = []   # the windows the room is measured on
        self._start_windows = 0
        self._starting = True                 # nothing above NO_EFFECT_DBFS yet

    @property
    def voiced_s(self) -> float:
        return self.loud_windows * WINDOW_S if self.voice_started is not None else 0.0

    def add(self, level: float, ended_at: float) -> None:
        self._levels.append(level)
        self._times.append(ended_at)
        if self._starting:
            run = self._levels[-_START_WINDOWS:]
            if len(run) < _START_WINDOWS or min(run) < NO_EFFECT_DBFS:
                return
            self._starting = False
            self._start_windows = len(self._levels) - _START_WINDOWS
            self._room_levels = run
        elif level > _SILENT_DBFS:
            self._room_levels.append(level)
        if len(self._room_levels) >= _ROOM_WINDOWS:
            recent = sorted(self._room_levels[-_ROOM_WINDOWS:])[: _ROOM_WINDOWS // 2]
            quiet = sum(recent) / len(recent)
            if self.room is None or quiet < self.room:
                self.room = quiet
                self._judge_again()
                return
        self._judge(len(self._levels) - 1)

    @property
    def quiet_start(self) -> int:
        """How many windows at the start were too quiet to measure the room on."""
        if self._starting:
            return len(self._levels)
        return self._start_windows

    def pressed(self) -> None:
        """The user ended the question. With no pause to measure a quiet room
        in, their voice itself set the level: judge by the floor instead."""
        if self.voice_started is None:
            self.room = NO_EFFECT_DBFS if self.room is None else min(self.room, NO_EFFECT_DBFS)
            self._judge_again()

    def quiet_for(self, now: float) -> float:
        """Seconds since the last loud window, 0 before the voice starts."""
        return 0.0 if self.voice_ended is None else now - self.voice_ended

    def _judge_again(self) -> None:
        self.voice_started = self.voice_ended = None
        self.loud_windows = 0
        for n in range(len(self._levels)):
            self._judge(n)

    def _is_loud(self, n: int) -> bool:
        if self.room is None or n < 0:
            return False
        return self._levels[n] >= max(self.room + VOICE_DB, FLOOR_DBFS)

    def _judge(self, n: int) -> None:
        if not self._is_loud(n):
            return
        if self.voice_started is None:
            run = range(n - _START_WINDOWS + 1, n + 1)
            if not all(self._is_loud(m) for m in run):
                return
            self.voice_started = self._times[run[0]] - WINDOW_S
            self.loud_windows = _START_WINDOWS
        else:
            self.loud_windows += 1
        self.voice_ended = self._times[n]


def to_stt_rate(pcm: bytes) -> bytes:
    """48 kHz to 16 kHz: a low-pass, then every third sample. Slow enough to
    run off the event loop."""
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if len(samples) == 0:
        return b""
    n = np.arange(_TAPS) - (_TAPS - 1) / 2
    cutoff = 0.45 / FACTOR   # of the recording rate: 7.2 kHz, under 16 kHz's half
    taps = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(_TAPS)
    taps = (taps / taps.sum()).astype(np.float32)
    padded = np.pad(samples, (_TAPS - 1) // 2)
    smooth = np.convolve(padded, taps, mode="valid")[::FACTOR]
    return np.clip(np.rint(smooth), -32768, 32767).astype("<i2").tobytes()


@dataclass
class Recording:
    how: str                      # press | silence | cap | stop
    failed: bool                  # the microphone stopped by itself
    pcm: bytes                    # 48 kHz mono 16-bit, trimmed
    voiced_s: float
    voice_started: float | None   # time.perf_counter()
    voice_ended: float | None

    @property
    def audio_s(self) -> float:
        return len(self.pcm) / (2 * RECORD_RATE)

    @property
    def heard(self) -> bool:
        # Compared in whole windows, so 0.3 s isn't lost to rounding.
        return round(self.voiced_s / WINDOW_S) >= round(MIN_VOICE_S / WINDOW_S)


class Listener:
    """Records one question. :meth:`open`, then :meth:`record`, which returns
    when the question ends; :meth:`end` ends it from outside."""

    def __init__(self, audio: Audio, max_s: float) -> None:
        self._audio = audio
        self._max_s = max_s
        self._how: str | None = None
        self._ended = asyncio.Event()
        self._queue: asyncio.Queue[bytes] | None = None

    def end(self, how: str) -> bool:
        """End the question (``press`` or ``stop``). False if it had ended."""
        if self._how is not None:
            return False
        self._how = how
        self._ended.set()
        return True

    async def open(self) -> None:
        self._queue = await self._audio.start_capture(voice_rate=RECORD_RATE)

    async def record(self) -> Recording:
        queue = self._queue
        assert queue is not None
        take = _Take()
        failed = False
        deadline = asyncio.get_running_loop().time() + self._max_s
        ended = asyncio.ensure_future(self._ended.wait())
        frame: asyncio.Future[bytes] | None = None
        try:
            while self._how is None:
                frame = frame or asyncio.ensure_future(queue.get())
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    self.end("cap")
                    break
                await asyncio.wait(
                    {frame, ended}, timeout=left, return_when=asyncio.FIRST_COMPLETED
                )
                if not frame.done():
                    continue
                data, frame = frame.result(), None
                if data == b"":   # the capture ended by itself
                    failed = self._how is None
                    self.end("stop")
                elif take.add(data):
                    self.end("silence")
            if self._how == "press":
                # The user may have been talking until the press: what was
                # already recorded by then belongs to the question.
                if frame is not None and frame.done():
                    take.add(frame.result())
                while not queue.empty():
                    take.add(queue.get_nowait())
                take.pressed()
        finally:
            for waiting in (frame, ended):
                if waiting is not None:
                    waiting.cancel()
            await self._audio.stop_capture(queue)
        assert self._how is not None
        log.info("question ended (%s): %s", self._how, take.summary())
        return Recording(
            how=self._how, failed=failed, pcm=take.pcm,
            voiced_s=take.loudness.voiced_s,
            voice_started=take.loudness.voice_started,
            voice_ended=take.loudness.voice_ended,
        )


class _Take:
    """The sound so far, judged window by window as it comes."""

    def __init__(self) -> None:
        self.loudness = Loudness()
        self._raw = bytearray()
        self._trim = int(RECORD_RATE * TRIM_S) * 2
        self._judged = self._trim
        self._began: float | None = None   # time.perf_counter() of the first sample

    @property
    def pcm(self) -> bytes:
        return bytes(self._raw[self._trim:])

    def pressed(self) -> None:
        # Only after a quiet start: otherwise the room was measured properly.
        if self.loudness.quiet_start:
            self.loudness.pressed()

    def summary(self) -> str:
        """Levels for the journal, to see on the robot what the room was."""
        room = self.loudness.room
        return (
            f"room {'unknown' if room is None else f'{room:.0f} dBFS'}, "
            f"quiet start {self.loudness.quiet_start} windows, "
            f"voice {self.loudness.voiced_s:.1f} s of {len(self.pcm) / (2 * RECORD_RATE):.1f} s"
        )

    def add(self, data: bytes) -> bool:
        """Add a frame. True once the user has been quiet for long enough."""
        self._raw.extend(data)
        if self._began is None:
            self._began = time.perf_counter() - len(self._raw) / (2 * RECORD_RATE)
        quiet = False
        while len(self._raw) - self._judged >= WINDOW * 2:
            window = np.frombuffer(
                bytes(self._raw[self._judged:self._judged + WINDOW * 2]), dtype="<i2"
            )
            self._judged += WINDOW * 2
            # By the recording, not the clock: frames can arrive in bursts.
            at = self._began + self._judged / (2 * RECORD_RATE)
            self.loudness.add(level_dbfs(window), at)
            quiet = self.loudness.quiet_for(at) >= QUIET_S - WINDOW_S / 2
        return quiet

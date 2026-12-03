"""Research mode: two switches, the participant code, and the timing log.

**Switches (L3, S3-14, S3-15).** ``measure`` writes timings to the log;
``waiting`` starts the waiting routine while an answer loads
(:mod:`rsc_host.routines.waiting`). Both are off by default and kept in ``research.json``, so a
reboot mid-session doesn't quietly stop measuring. The participant code (P1)
is memory only and cleared at every start, so a code left from the last
session can't mislabel the next one.

**The log (L1, L4, S3-36, S3-37).** JSON Lines in ``<state folder>/logs/``,
``startup-<startup_count>-<part>.jsonl``, the next part at
:data:`LOG_PART_BYTES`. Nothing is ever renamed or deleted, so a copy taken
mid-session is never half-renamed. One line::

    {"time": 1763460000.12, "seconds": 812.004, "startup_count": 7,
     "participant": "P07", "service": "llm", "event": "llm_first_token",
     "turn": "5f0c…", "data": {}}

``time`` is wall-clock (can be wrong offline: no battery-backed clock);
``seconds`` is ``time.perf_counter()``, for durations, and restarts with the
process, which is why every line carries ``startup_count``. Timings and ids
only, never chat text (L1).

**One writer (REVIEW-2 LG2).** Lines go through one queue to one writer task,
which writes on its own thread: each line is flushed at once, ``fsync`` runs
once per turn, and nothing here ever raises into chat. When the log can't be
written, or the disk is below :data:`~rsc_host.state.FREE_FLOOR_MB`,
``log_ok`` turns false, ``log_error`` says why and ``research.changed`` is
published (S3-41). When it can be written again, a ``log_error`` line records
what was lost.

Lines written (S3-38), by ``service``/``event``:

=========  ================  =================================================
research   header            at start if measuring, and when measuring turns on
research   research          a switch or the participant code changed
research   log_error         the log works again after failing
listen     start             by, conversation_id, unmuted
listen     user_speech_start (none)
listen     user_speech_end   (none): the user's last sound
listen     end               how, audio_s, voiced_s
stt        start / end       audio_s / characters, empty
chat       turn_start        source, characters, conversation, new_chat, waiting,
                             onboarding (only true, and only in the welcome)
llm        llm_request       messages, characters, estimated_tokens, window_turns
llm        llm_first_token   (none)
llm        llm_end           Ollama's timings, done_reason, the host's chunks
speak      sentence          index, characters, synth_s, waited_s
speak      robot_speech_start (none)
speak      robot_speech_end  outcome, sentences
chat       turn_end          outcome, reason, stopped_by, truncated, spoken, ...
routine    start             routine, run_id
routine    action_start      action
routine    action_end        action, how (done, cut)
routine    action_skipped    action, why
routine    cue               (none): the button light, as the answer starts
routine    end               outcome, reason, actions (how many ran; not in the
                             welcome)
routine    step              step (the welcome, from here on)
routine    smile             seconds (from SAD shown), or timeout
routine    skipped           step (0: skipped before it started)
routine    cancelled         step, why
robot      state             every robot.state change
robot      button            a press, with the state it arrived in
system     sample            once a second while measuring
=========  ================  =================================================

A line about a moment that had already passed when it was known (the user's
last sound) carries that moment's time, so lines are not strictly in order.

``scripts/timing_report.py`` reads them.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from pydantic import BaseModel, field_validator

from rsc_host.dispatch import Dispatcher
from rsc_host.errors import PeripheralBusyError
from rsc_host.events import EventBus
from rsc_host.protocol import Event
from rsc_host.state import FREE_FLOOR_MB, StateStore, free_mb

log = logging.getLogger(__name__)

STATE_KEY = "research"
PARTICIPANT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
LOG_PART_BYTES = 10 * 1024 * 1024
SAMPLE_INTERVAL_S = 1.0
LAG_TICK_S = 0.1
BUSY_MESSAGE = "The robot is answering"


def log_name(startup_count: int, part: int) -> str:
    return f"startup-{startup_count:04d}-{part:02d}.jsonl"


# ---- the writer ----


class LogWriter:
    """One queue, one writer task, one thread for the file."""

    def __init__(
        self,
        directory: Path | None,
        startup_count: int | None,
        on_change: Callable[[], None],
        *,
        part_bytes: int = LOG_PART_BYTES,
    ) -> None:
        self.directory = directory
        self.startup_count = startup_count
        self.part_bytes = part_bytes
        self.ok = True
        self.error: str | None = None
        self.file: Path | None = None
        self._on_change = on_change
        self._part = 0
        self._fh: Any = None
        self._size = 0
        self._lost = 0
        self._failed_error: str | None = None
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="research-log")
        self._task: asyncio.Task[None] | None = None
        if directory is None or startup_count is None:
            self.ok = False
            self.error = "no writable state folder"

    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._queue.put_nowait(("stop", None))
            try:
                await asyncio.wait_for(self._task, 5.0)
            except (TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        await asyncio.get_running_loop().run_in_executor(self._executor, self._close)
        self._executor.shutdown(wait=True)

    def write(self, line: dict[str, Any]) -> None:
        """Queue a line. Never blocks, never raises."""
        self._queue.put_nowait(("line", line))

    def sync(self) -> None:
        """Ask for one ``fsync``, at the end of a turn."""
        self._queue.put_nowait(("fsync", None))

    async def drain(self) -> None:
        """Wait until everything queued so far is written (tests, shutdown)."""
        done = asyncio.get_running_loop().create_future()
        self._queue.put_nowait(("mark", done))
        await done

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            kind, value = await self._queue.get()
            if kind == "stop":
                return
            if kind == "mark":
                if not value.done():
                    value.set_result(None)
                continue
            before = (self.ok, self.error, self.file)
            try:
                if kind == "line":
                    await loop.run_in_executor(self._executor, self._write, value)
                elif kind == "fsync":
                    await loop.run_in_executor(self._executor, self._fsync)
            except Exception:  # never into chat
                log.exception("research log writer failed")
            if (self.ok, self.error, self.file) != before:
                self._on_change()

    # ---- on the writer's thread ----

    def _write(self, line: dict[str, Any]) -> None:
        if self.directory is None or self.startup_count is None:
            self._lost += 1
            return
        try:
            space = free_mb(self.directory)
            if space is not None and space < FREE_FLOOR_MB:
                raise OSError(f"storage full: {space} MB free, below {FREE_FLOOR_MB} MB")
            if not self.ok:
                # Working again: say what was lost before carrying on.
                note = dict(line)
                note.update(
                    service="research", event="log_error", turn=None,
                    data={"error": self._failed_error, "lost_lines": self._lost},
                )
                self._append(json.dumps(note, separators=(",", ":")) + "\n")
                self._lost = 0
                self.ok, self.error = True, None
            self._append(json.dumps(line, separators=(",", ":")) + "\n")
        except (OSError, ValueError, TypeError) as exc:
            self._lost += 1
            if self.ok or self.error != str(exc):
                log.warning("research log stopped: %s", exc)
            self.ok, self.error = False, str(exc)
            self._failed_error = str(exc)
            self._close()

    def _append(self, text: str) -> None:
        data = text.encode("utf-8")
        if self._fh is None or self._size + len(data) > self.part_bytes and self._size > 0:
            self._open_next()
        self._fh.write(data)
        self._fh.flush()
        self._size += len(data)

    def _open_next(self) -> None:
        assert self.directory is not None and self.startup_count is not None
        self._close()
        logs = self.directory / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        while True:
            self._part += 1
            target = logs / log_name(self.startup_count, self._part)
            # A part left by an earlier run with the same count (its counter
            # couldn't be saved) is never appended to or overwritten.
            if not target.exists():
                break
        self._fh = open(target, "ab")  # noqa: SIM115 (kept open across writes)
        self._size = 0
        self.file = target

    def _fsync(self) -> None:
        if self._fh is not None:
            try:
                os.fsync(self._fh.fileno())
            except OSError as exc:
                log.warning("research log fsync failed: %s", exc)

    def _close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except OSError:
                pass
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None


# ---- system samples (S3-39) ----


class Sampler:
    """CPU %, memory, temperature, frequency and throttling from /proc and
    /sys. Fields that can't be read are None (a laptop has no throttled flags)."""

    def __init__(self) -> None:
        self._last_cpu: tuple[int, int] | None = None
        self._vcgencmd = shutil.which("vcgencmd")

    def read(self) -> dict[str, Any]:
        return {
            "cpu_percent": self._cpu_percent(),
            "mem_used_mb": _mem_used_mb(),
            "cpu_temp_c": _read_number("/sys/class/thermal/thermal_zone0/temp", 1000.0),
            "cpu_freq_mhz": _read_number(
                "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", 1000.0
            ),
            "throttled": self._throttled(),
        }

    def _cpu_percent(self) -> float | None:
        try:
            with open("/proc/stat", encoding="ascii") as fh:
                fields = [int(x) for x in fh.readline().split()[1:]]
        except (OSError, ValueError):
            return None
        idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
        total = sum(fields)
        previous, self._last_cpu = self._last_cpu, (total, idle)
        if previous is None or total <= previous[0]:
            return None
        busy = (total - previous[0]) - (idle - previous[1])
        return round(100.0 * busy / (total - previous[0]), 1)

    def _throttled(self) -> str | None:
        if self._vcgencmd is None:
            return None
        try:
            out = subprocess.run(
                [self._vcgencmd, "get_throttled"], capture_output=True, text=True, timeout=2
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        return out.split("=", 1)[1] if "=" in out else (out or None)


def _read_number(path: str, divide: float) -> float | None:
    try:
        with open(path, encoding="ascii") as fh:
            return round(int(fh.read().strip()) / divide, 1)
    except (OSError, ValueError):
        return None


def _mem_used_mb() -> int | None:
    try:
        values: dict[str, int] = {}
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                values[key] = int(rest.split()[0])
        return (values["MemTotal"] - values["MemAvailable"]) // 1024
    except (OSError, ValueError, KeyError, IndexError):
        return None


# ---- event-loop lag (S3-40) ----


class LagWatchdog:
    """Sleeps :data:`LAG_TICK_S` over and over and records how late it wakes.

    Runs while a turn runs; the worst lag goes on ``turn_end``. It measures the
    risk of running chat inside the daemon (D1): anything that blocks the loop
    also delays flipper ramps and the keepalive pings.
    """

    def __init__(self, tick_s: float = LAG_TICK_S) -> None:
        self.tick_s = tick_s
        self.worst_s = 0.0
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self.worst_s = 0.0
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run())

    def stop(self) -> float:
        """Stop and return the worst lag seen, in seconds."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        return self.worst_s

    async def _run(self) -> None:
        while True:
            before = time.perf_counter()
            await asyncio.sleep(self.tick_s)
            late = time.perf_counter() - before - self.tick_s
            if late > self.worst_s:
                self.worst_s = late


# ---- the research state ----


def _git_commit() -> str | None:
    """The checked-out commit, read from ``.git`` (no git binary needed)."""
    root = Path(__file__).resolve().parent.parent / ".git"
    try:
        head = (root / "HEAD").read_text("ascii").strip()
        if not head.startswith("ref: "):
            return head or None
        ref = head[5:]
        ref_file = root / ref
        if ref_file.exists():
            return ref_file.read_text("ascii").strip() or None
        for line in (root / "packed-refs").read_text("ascii").splitlines():
            if line.endswith(" " + ref):
                return line.split(" ", 1)[0]
    except OSError:
        return None
    return None


def _clock_synced() -> bool | None:
    """systemd-timesyncd's flag file; None where timesyncd isn't used."""
    if Path("/run/systemd/timesync/synchronized").exists():
        return True
    if Path("/run/systemd/timesync").exists():
        return False
    return None


class TurnLog:
    """A turn's view of the log: the switch and code as they were at its start
    (S3-42), so it logs to its end even if measuring is switched off. The welcome
    has one without a turn."""

    def __init__(self, research: Research | None, turn_id: str | None) -> None:
        self._research = research
        self.turn_id = turn_id
        self.enabled = bool(research and research.measure)
        self.participant = research.participant if research else None
        self.waiting = bool(research and research.waiting)

    def line(
        self, service: str, event: str, data: dict[str, Any] | None = None,
        *, at: float | None = None,
    ) -> None:
        """``at``: the ``perf_counter`` moment the line is about, if not now."""
        if self.enabled and self._research is not None:
            self._research.write(
                service, event, turn=self.turn_id, data=data,
                participant=self.participant, at=at,
            )

    def sync(self) -> None:
        if self.enabled and self._research is not None:
            self._research.writer.sync()


_CURRENT = object()


class Research:
    def __init__(
        self,
        store: StateStore,
        bus: EventBus,
        startup_count: int | None,
        *,
        part_bytes: int = LOG_PART_BYTES,
    ) -> None:
        self._store = store
        self._bus = bus
        self.startup_count = startup_count
        saved = store.read(STATE_KEY)
        self.measure = saved.get("measure") is True
        self.waiting = saved.get("waiting") is True
        self.participant: str | None = None  # never kept across a start (P1)
        self.writer = LogWriter(
            store.directory, startup_count, self._log_changed, part_bytes=part_bytes
        )
        self.sampler = Sampler()
        self.watchdog = LagWatchdog()
        #: Filled by the wiring: model, options and Ollama facts for the header.
        self.header_info: Callable[[], Awaitable[dict[str, Any]]] | None = None
        self._sample_task: asyncio.Task[None] | None = None
        self._pending: set[asyncio.Task[Any]] = set()

    # ---- lifecycle ----

    async def start(self) -> None:
        self.writer.start()
        if self.measure:
            self._spawn(self._header())
            self._start_sampling()

    async def stop(self) -> None:
        self._stop_sampling()
        self.watchdog.stop()
        for task in list(self._pending):
            task.cancel()
        await self.writer.stop()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    # ---- writing ----

    def write(
        self,
        service: str,
        event: str,
        *,
        turn: str | None = None,
        data: dict[str, Any] | None = None,
        participant: Any = _CURRENT,
        at: float | None = None,
    ) -> None:
        """Queue one line, whatever the switch says (callers decide)."""
        now = time.perf_counter()
        seconds = now if at is None else at
        self.writer.write({
            "time": time.time() - (now - seconds),
            "seconds": seconds,
            "startup_count": self.startup_count,
            "participant": self.participant if participant is _CURRENT else participant,
            "service": service,
            "event": event,
            "turn": turn,
            "data": data or {},
        })

    def log(
        self, service: str, event: str, *, turn: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Queue a line only while measuring."""
        if self.measure:
            self.write(service, event, turn=turn, data=data)

    def turn_log(self, turn_id: str | None) -> TurnLog:
        return TurnLog(self, turn_id)

    async def _header(self) -> None:
        seconds = time.perf_counter()
        info: dict[str, Any] = {}
        if self.header_info is not None:
            try:
                info = await self.header_info()
            except Exception:
                log.exception("research header: could not gather everything")
        from rsc_host import __version__

        data = {
            "startup_count": self.startup_count,
            "host_version": __version__,
            "git_commit": _git_commit(),
            **info,
            "measure": self.measure,
            "waiting": self.waiting,
            "participant": self.participant,
            "clock_synced": _clock_synced(),
        }
        line_time = time.time() - (time.perf_counter() - seconds)
        self.writer.write({
            "time": line_time, "seconds": seconds, "startup_count": self.startup_count,
            "participant": self.participant, "service": "research", "event": "header",
            "turn": None, "data": data,
        })

    # ---- sampling ----

    def _start_sampling(self) -> None:
        if self._sample_task is None:
            self._sample_task = asyncio.get_running_loop().create_task(self._sample_loop())

    def _stop_sampling(self) -> None:
        if self._sample_task is not None:
            self._sample_task.cancel()
            self._sample_task = None

    async def _sample_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                data = await loop.run_in_executor(None, self.sampler.read)
                self.log("system", "sample", data=data)
            except Exception:
                log.exception("research sample failed")
            await asyncio.sleep(SAMPLE_INTERVAL_S)

    # ---- status and changes ----

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "measure": self.measure,
            "waiting": self.waiting,
            "participant": self.participant,
            "log_ok": self.writer.ok,
            "log_file": str(self.writer.file) if self.writer.file else None,
            "free_mb": free_mb(self._store.directory),
            "startup_count": self.startup_count,
        }
        if not self.writer.ok:
            out["log_error"] = self.writer.error
        return out

    def _log_changed(self) -> None:
        self._spawn(self._publish())

    async def _publish(self) -> None:
        await self._bus.publish(
            Event(topic="research.changed", source="host", data=self.status())
        )

    async def change(
        self,
        *,
        measure: bool | None,
        waiting: bool | None,
        participant: str | None,
        busy: bool,
        on_participant_change: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """``research.set``. Raises :class:`PeripheralBusyError` for a code while
        answering (S3-16), and ``ValueError`` for a bad code."""
        if participant is not None:
            if busy:
                raise PeripheralBusyError(BUSY_MESSAGE)
            if participant and not PARTICIPANT_PATTERN.match(participant):
                raise ValueError(
                    "participant must be 1-16 letters, digits, '-' or '_' ('' clears it)"
                )
        was_measuring = self.measure
        changed = False
        if measure is not None and measure != self.measure:
            self.measure, changed = measure, True
        if waiting is not None and waiting != self.waiting:
            self.waiting, changed = waiting, True
        switches_changed = changed
        code_changed = False
        if participant is not None:
            new = participant or None
            if new != self.participant:
                self.participant, changed, code_changed = new, True, True
        if not changed:
            return self.status()

        if switches_changed:
            try:
                self._store.write(STATE_KEY, {"measure": self.measure, "waiting": self.waiting})
            except OSError as exc:
                log.warning("research switches not saved: %s", exc)
        if self.measure or was_measuring:
            # The line that says what changed, also the one that ends a session.
            self.write("research", "research", data={
                "measure": self.measure, "waiting": self.waiting,
                "participant": self.participant,
            })
        if self.measure and not was_measuring:
            self._spawn(self._header())
            self._start_sampling()
        elif was_measuring and not self.measure:
            self._stop_sampling()
        if code_changed and on_participant_change is not None:
            await on_participant_change()
        await self._publish()
        return self.status()


# ---- verbs ----


class _ResearchSetArgs(BaseModel):
    measure: bool | None = None
    waiting: bool | None = None
    participant: str | None = None

    @field_validator("participant")
    @classmethod
    def _code(cls, value: str | None) -> str | None:
        if value and not PARTICIPANT_PATTERN.match(value):
            raise ValueError("participant must be 1-16 letters, digits, '-' or '_' ('' clears it)")
        return value


class _EmptyArgs(BaseModel):
    pass


def register_research_verbs(
    dispatcher: Dispatcher,
    research: Research,
    *,
    is_busy: Callable[[], bool],
    on_participant_change: Callable[[], Awaitable[None]],
    check_participant: Callable[[], None] = lambda: None,
) -> None:
    """``check_participant`` raises to refuse a code (the welcome is running)."""

    @dispatcher.verb("research.status", args_model=_EmptyArgs)
    async def _research_status(_args: _EmptyArgs) -> dict:
        return research.status()

    @dispatcher.verb("research.set", args_model=_ResearchSetArgs)
    async def _research_set(args: _ResearchSetArgs) -> dict:
        if args.participant is not None:
            check_participant()
        return await research.change(
            measure=args.measure,
            waiting=args.waiting,
            participant=args.participant,
            busy=is_busy(),
            on_participant_change=on_participant_change,
        )

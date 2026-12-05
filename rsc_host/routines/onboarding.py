"""The welcome (step 8): the robot says hello, explains itself, invites a first
question, asks to be made to smile, and finishes.

It runs once, from a console's Start button, in a new "Welcome" chat. "Onboarded"
is ``settings.onboarding`` turned off, which the end of the welcome and Skip do.

The robot is claimed the whole time (state ``welcome``) except in step 3, where one
question is accepted, and only in the Welcome chat. The welcome takes the robot
back when the answer has ended.

The connection that pressed Start owns the run: its end cancels the welcome, and
only it may skip.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rsc_host.errors import PeripheralBusyError, PeripheralUnavailableError
from rsc_host.motion import Owner, current_owner
from rsc_host.robot_state import IDLE, WELCOME, WELCOME_MESSAGE
from rsc_host.routines.body import ActionFailed, Body, FlipperStopped
from rsc_host.routines.waiting import LOCKS
from rsc_host.voice.speaker import Speaker, SpeakerHooks, SpeechResult

if TYPE_CHECKING:
    from rsc_host.chat.service import ChatService
    from rsc_host.peripherals.registry import Peripherals
    from rsc_host.routines.runner import RoutineRunner, Run

log = logging.getLogger(__name__)

# ---- The words and the numbers. Change one, restart the host. Times are in
# seconds. Flipper speeds are -1 to 1. ----

CHAT_TITLE = "Welcome"

# The robot's lines, by step (Kevin's words)
GREETING = "Hi, I am RSC, your Robot Study Companion."
INTRO = (
    "I can answer questions, explain topics and read text files you give me. "
    "I am a machine, which means I can be slow or wrong.",
    "I work without the internet. Our chats are saved automatically for next time.",
    "If you think I'm wrong, just tell me, and I'll try again.",
)
LIGHT = "This is my light."
FLIPPERS = "And these are my flippers."
FIRST_QUESTION = "Ask me anything. Type it, or press my button and speak."
SMILE = "Now try to make me smile. Choose a happy face for my screen."
FINISH = "You are all ready. Happy studying!"

# How long it waits, and may take
FIRST_QUESTION_S = 180.0      # step 3, until a question starts
SMILE_S = 120.0               # step 4, after the line
MAX_S = 900.0                 # the whole welcome is cut off after this

# Time to read a line that isn't spoken
READ_S = 1.0
READ_CHAR_S = 0.06

# Text to speech that was down is asked again before a line, for at most this long
TTS_CHECK_S = 0.5

# Faces
GREETING_FACE = "HAPPY"       # step 1 only
SAD_FACE = "SAD"              # step 4
SMILE_FACE = "HAPPY"          # what counts as a smile

# Step 2: the ring, one colour after the other
RING_COLOURS: tuple[dict[str, Any], ...] = (
    {"r": 150, "g": 0, "b": 0},
    {"r": 0, "g": 150, "b": 0},
)
RING_COLOUR_S = 1.5

# Step 2: both flippers, opposite ways, out and back
FLIPPERS_OUT_S = 0.4
FLIPPERS_BACK_S = 0.4
FLIPPERS_OUT = {"left": 1.0, "right": -1.0}
FLIPPERS_BACK = {"left": -1.0, "right": 1.0}

# Steps 1 and 5: the wave, one flipper, out and back, a few times
WAVE_OUT_S = 0.5
WAVE_BACK_S = 0.5
WAVE_OUT = {"right": 1.0}
WAVE_BACK = {"right": -1.0}
WAVE_TIMES = 2

# --------------------------------------------------------------------------

#: Not refused in step 4. Choosing a face in a console also turns cycling off.
FACE_VERBS = frozenset({"cyd.mood", "cyd.mood_cycle"})
QUESTION_STEP = 3
SMILE_STEP = 4
STEPS = 5


@dataclass
class Onboarding(Body):
    # Tests pass shorter times.
    first_question_s: float = FIRST_QUESTION_S
    smile_s: float = SMILE_S
    max_s: float = MAX_S
    read_s: float = READ_S
    read_char_s: float = READ_CHAR_S
    ring_colour_s: float = RING_COLOUR_S
    flippers_s: tuple[float, float] = (FLIPPERS_OUT_S, FLIPPERS_BACK_S)
    wave_s: tuple[float, float] = (WAVE_OUT_S, WAVE_BACK_S)

    name = "onboarding"
    busy_message = WELCOME_MESSAGE
    finishes = True
    stopped_outcome = "cancelled"
    time_up = ("failed", "timeout")

    def __post_init__(self) -> None:
        self._chat: ChatService | None = None
        self._runner: RoutineRunner | None = None
        self._run: Run | None = None
        self.cyd.on_mood = self._face_chosen
        self._new_run()

    @classmethod
    def of(cls, p: Peripherals, **times: Any) -> Onboarding:
        return cls(
            flippers={"left": p.flipper_left, "right": p.flipper_right},
            servos=p.servo_backend, motion=p.motion, ring=p.ring, cyd=p.cyd, **times,
        )

    def connect(self, chat: ChatService, runner: RoutineRunner) -> None:
        """Once chat exists."""
        self._chat, self._runner = chat, runner

    @property
    def chat(self) -> ChatService:
        assert self._chat is not None
        return self._chat

    @property
    def runner(self) -> RoutineRunner:
        assert self._runner is not None
        return self._runner

    def _new_run(self) -> None:
        super()._new_run()
        self.locks = LOCKS
        self.chat_id = uuid.uuid4().hex
        self._step = 0
        self._speaker: Speaker | None = None
        self._open = False                         # a question is accepted
        self._asked = asyncio.Event()              # it was saved
        self._answer_over: asyncio.Event | None = None
        self._smiled_at: float | None = None       # time.perf_counter()
        self._smiled = asyncio.Event()
        self._made = asyncio.Event()               # the chat is there

    # ---- the commands ----

    @property
    def running(self) -> bool:
        return self._run is not None

    async def begin(self) -> dict[str, Any]:
        """``routine.run``. Returns once the Welcome chat is there."""
        chat, runner = self.chat, self.runner
        # Nothing awaits before the run exists, so no other command, and no
        # closing connection, can come between.
        other = runner.current
        if other is not None:
            raise PeripheralBusyError(other.routine.busy_message)
        if runner.closed:
            raise PeripheralBusyError("The robot is shutting down")
        chat.robot.claim(None, WELCOME)
        try:
            chat.require_room()
        except BaseException:
            chat.robot.set_idle()
            raise
        self._new_run()
        runner.start(self, None, chat.research.turn_log(None), current_owner.get())
        run = self._run = runner.current
        assert run is not None
        waits = [asyncio.ensure_future(e.wait()) for e in (self._made, run.over)]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        if not self._made.is_set():
            raise PeripheralUnavailableError("The welcome could not start")
        return {"run_id": run.run_id, "conversation_id": self.chat_id}

    async def skip(self) -> dict[str, Any]:
        """``routine.skip``. With no run: the robot counts as onboarded (S8-09)."""
        run = self._run
        if run is not None:
            if run.owner is not current_owner.get():
                raise PeripheralBusyError(WELCOME_MESSAGE)
            await self._stop(run, "skipped", None)
            if run.outcome in ("done", "skipped"):
                return {"skipped": True}
        if self.chat.settings.onboarding:
            self.chat.research.log("routine", "skipped", data={"step": 0})
            await self.chat.settings.change(onboarding=False)
        return {"skipped": True}

    async def connection_closed(self, owner: Owner) -> None:
        """OB6 to OB8: only the connection that pressed Start matters."""
        run = self._run
        if run is not None and run.owner is owner:
            await self._stop(run, "cancelled", "console_closed")

    async def _stop(self, run: Run, outcome: str, reason: str | None) -> None:
        """Stop the run, and the step 3 answer with it (S8-29)."""
        turn_id = self.chat.welcome_turn_id()
        if await self.runner.stop_run(run, outcome, reason) and turn_id is not None:
            await self.chat.stop_welcome_turn(turn_id)

    async def cancel(self, reason: str) -> bool:
        """Only the welcome: a step 3 answer goes on. True if this ended it."""
        run = self._run
        return run is not None and await self.runner.stop_run(run, "cancelled", reason)

    # ---- for chat ----

    def check_question(self, conversation_id: str | None) -> None:
        """Refuse a question anywhere but in the Welcome chat, in step 3."""
        if not self.running:
            return
        # While the answer runs, the claim refuses as it always does.
        answering = self.chat.robot.state not in (IDLE, WELCOME)
        if conversation_id == self.chat_id and (self._open or answering):
            return
        raise PeripheralBusyError(WELCOME_MESSAGE)

    def question_saved(self, answer_over: asyncio.Event) -> None:
        self._open = False
        self._answer_over = answer_over
        self._asked.set()

    async def silence(self) -> bool:
        """``audio.stop_play``: only this line. Its text stays, and it goes on."""
        speaker = self._speaker
        if speaker is None:
            return False
        await speaker.stop()
        return True

    def status(self, run: Run) -> dict[str, Any]:
        return {
            **run.summary(), "step": self._step, "of": STEPS,
            "conversation_id": self.chat_id,
        }

    # ---- the routine ----

    async def play(self, run: Run) -> None:
        await self._close_microphone()
        await self.chat.robot.announce(run.tlog)
        await self.chat.open_welcome(self.chat_id, CHAT_TITLE)
        self._made.set()
        steps: tuple[Callable[[Run], Awaitable[None]], ...] = (
            self._greeting, self._intro, self._first_question, self._smile, self._finish,
        )
        for number, do in enumerate(steps, 1):
            await self._enter(run, number)
            await do(run)

    async def _enter(self, run: Run, step: int) -> None:
        self._step = step
        self.locks = LOCKS - FACE_VERBS if step == SMILE_STEP else LOCKS
        run.line("step", {"step": step})
        await self.chat.publish("routine.step", {
            "run_id": run.run_id, "routine": self.name, "step": step, "of": STEPS,
            "locks": sorted(self.locks),
        })

    async def _greeting(self, _run: Run) -> None:
        await self._show(GREETING_FACE)
        await self._say(GREETING, self._wave)
        await self._show_off()

    async def _intro(self, _run: Run) -> None:
        for line in INTRO:
            await self._say(line)
        await self._say(LIGHT, self._colours)
        await self._say(FLIPPERS, self._both_flippers)

    async def _first_question(self, run: Run) -> None:
        await self._say(FIRST_QUESTION)
        chat = self.chat
        self._open = True
        chat.robot.set_idle()
        await chat.robot.announce(run.tlog)
        try:
            async with asyncio.timeout(self.first_question_s):
                await self._asked.wait()
        except TimeoutError:
            # Someone may be speaking, or their question is just being saved.
            while not self._asked.is_set() and (over := chat.turn_over()) is not None:
                await over.wait()
        self._open = False
        if self._answer_over is not None:
            await self._answer_over.wait()
        chat.robot.claim(None, WELCOME)    # free: every other question is refused
        await self._close_microphone()
        await chat.robot.announce(run.tlog)

    async def _smile(self, run: Run) -> None:
        await self._show(SAD_FACE)
        sad_at = time.perf_counter()
        await self._say(SMILE)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._smiled.wait(), self.smile_s)
        if self._smiled_at is None:
            run.line("smile", {"timeout": True})
            await self._show_off()
        else:
            run.line("smile", {"seconds": round(self._smiled_at - sad_at, 3)})
            self._face_shown = False    # the chosen face ended SAD, and stays

    async def _finish(self, _run: Run) -> None:
        await self._say(FINISH, self._wave)

    def _face_chosen(self, face: str) -> None:
        """A console sent ``cyd.mood``. What the screen shows by itself (cycling)
        doesn't come here."""
        if self._step == SMILE_STEP and face == SMILE_FACE and self._smiled_at is None:
            self._smiled_at = time.perf_counter()
            self._smiled.set()

    # ---- a line ----

    async def _say(self, text: str, act: Callable[[], Awaitable[None]] | None = None) -> None:
        """Show the line, then say it. ``act`` starts with the first sound, or at
        once when the line isn't spoken. Returns when both are over."""
        loop = asyncio.get_running_loop()
        await self.chat.say_line(self.chat_id, text)
        read_until = loop.time() + self.read_s + self.read_char_s * len(text)
        sound = asyncio.Event()

        async def _aloud() -> None:
            result: SpeechResult | None = None
            try:
                if await self._can_speak():
                    result = await self._speak(text, sound)
            finally:
                sound.set()
            if result is None or result.outcome == "failed":
                await asyncio.sleep(read_until - loop.time())

        async def _with_it(act: Callable[[], Awaitable[None]]) -> None:
            await sound.wait()
            await act()

        async with asyncio.TaskGroup() as group:
            group.create_task(_aloud())
            if act is not None:
                group.create_task(_with_it(act))

    async def _can_speak(self) -> bool:
        voice = self.chat.voice
        if voice.io is None:
            return False
        try:
            if await voice.speaker_muted():
                return False
        except Exception:
            log.exception("could not read whether the speaker is muted")
        return voice.tts.ready or await voice.tts.describe(TTS_CHECK_S)

    async def _speak(self, text: str, sound: asyncio.Event) -> SpeechResult:
        async def _started() -> None:
            sound.set()

        async def _done(_result: SpeechResult) -> None: ...

        speaker = self.chat.voice.speaker(SpeakerHooks(
            opening=self._close_microphone, started=_started,
            sentence=lambda *_: None, done=_done,
        ))
        self._speaker = speaker    # stays there if this is cancelled: see stop_moving
        speaker.start()
        speaker.say(text)
        speaker.finish()
        result = await speaker.wait()
        self._speaker = None
        return result

    async def _close_microphone(self) -> None:
        io = self.chat.voice.io
        if io is not None:
            await io.audio.stop_capture()

    # ---- what it does with its body ----

    async def _wave(self) -> None:
        out_s, back_s = self.wave_s
        await self._try_move(*[(WAVE_OUT, out_s), (WAVE_BACK, back_s)] * WAVE_TIMES)

    async def _both_flippers(self) -> None:
        out_s, back_s = self.flippers_s
        await self._try_move((FLIPPERS_OUT, out_s), (FLIPPERS_BACK, back_s))

    async def _try_move(self, *moves: tuple[dict[str, float], float]) -> None:
        """The welcome goes on without a flipper that is broken or someone else's."""
        self._check_flippers()
        if self._flippers_off is not None:
            return
        try:
            await self._move(*moves)
        except ActionFailed as exc:
            log.warning("welcome: flippers: %s", exc)
            await self._stop_flippers()
        except FlipperStopped:
            await self._stop_flippers()

    async def _colours(self) -> None:
        if not self.ring.available:
            return
        self._remember_ring()
        for colour in RING_COLOURS:
            await self._light("solid", colour)
            await asyncio.sleep(self.ring_colour_s)
        await self._put_ring_back()

    # ---- the end ----

    async def stop_moving(self) -> None:
        speaker, self._speaker = self._speaker, None
        quiet = speaker.stop() if speaker is not None else asyncio.sleep(0)
        await asyncio.gather(self._stop_flippers(), quiet)

    async def closing(self, run: Run) -> None:
        self._open = False
        chat = self.chat
        if run.outcome == "skipped":
            run.line("skipped", {"step": self._step})
        elif run.outcome == "cancelled":
            run.line("cancelled", {"step": self._step, "why": run.reason})
        run.line("end", {"outcome": run.outcome, "reason": run.reason})
        run.tlog.sync()
        chat.welcome_ended()
        if run.outcome in ("done", "skipped"):
            await chat.settings.change(onboarding=False)

    async def released(self, run: Run) -> None:
        self._run = None
        robot = self.chat.robot
        if robot.state == WELCOME:    # not while a step 3 answer goes on
            robot.set_idle()
            await robot.announce(run.tlog)

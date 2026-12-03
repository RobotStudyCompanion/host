"""The waiting routine (step 7), wired as ``__main__`` wires it, on the fake
hardware. ``plans/step-7-waiting.md`` section 4 lists what these cover.

The times are shortened. The real ones are checked by themselves
(:class:`TestNumbers`).
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import random
import subprocess
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import websockets

from rsc_host.auth import TokenAuth
from rsc_host.chat import service as chat_service
from rsc_host.config import VoiceSettings
from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.motion import Owner, current_owner
from rsc_host.peripherals import button_led as button_led_module
from rsc_host.peripherals.cyd import CydBridge, curated_cyd_verbs
from rsc_host.peripherals.registry import Peripherals, setup
from rsc_host.protocol import ErrorCode
from rsc_host.routines import Waiting, waiting
from rsc_host.routines.waiting import ACTIONS, LOCKS, Pool
from rsc_host.server import Server
from rsc_host.state import StateStore
from rsc_host.voice import VoiceIO
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts
from tests.voice_rig import FRAME, LED_PIN, room, speech

TOKEN = "waiting-test-token"
REPORT = Path(__file__).resolve().parent.parent / "scripts" / "timing_report.py"
BLUE = {"r": 0, "g": 40, "b": 120, "period_ms": 2000}
YELLOW = {"r": 255, "g": 200, "b": 0}

#: Short times, so a wait of a second sees several actions.
SHORT: dict[str, Any] = {
    "first_s": (0.05, 0.06), "gap_s": (0.10, 0.12),
    "excited_s": 0.04, "rainbow_s": 0.04,
    "flippers_s": (0.03, 0.03), "wave_s": (0.02, 0.02),
}


class Robot:
    def __init__(self, rig: Rig, p: Peripherals, w: Waiting,
                 fake: FakeOllama, stt: FakeStt, tts: FakeTts) -> None:
        self.rig, self.p, self.w = rig, p, w
        self.fake, self.stt, self.tts = fake, stt, tts
        self.drives: list[tuple[str, float]] = []     # every flipper command
        servo = p.servo_backend
        drive = servo.set_speed

        async def _noting(servo_id: str, speed: float) -> None:
            self.drives.append((servo_id, speed))
            await drive(servo_id, speed)

        servo.set_speed = _noting                     # type: ignore[method-assign]
        self._serial_before = len(p.serial_backend.written())

    # ---- doing ----

    async def waiting_on(self, **research: Any) -> None:
        await self.rig.ok("research.set", waiting=True, **research)

    async def wait_for_answer(self, **args: Any) -> str:
        """Ask a typed question the model never answers; its turn id."""
        self.fake.mode = "stall"
        turn_id = (await self.rig.send(**args))["turn_id"]
        await self.rig.until(lambda: self.rig.of("routine.started", turn_id))
        return turn_id

    async def idle(self) -> None:
        await self.rig.until(
            lambda: [d["state"] for d in self.rig.of("robot.state")][-1:] == ["idle"], 8.0)

    async def ask_aloud(self, *, words: bool = True, until: str | None = None) -> str:
        """A spoken question; its turn id."""
        turn_id = (await self.rig.ok("chat.listen"))["turn_id"]
        await self.rig.until(lambda: self.p.audio.is_listening)
        data = room(0.6) + (speech(0.6) + room(1.3) if words else room(0.5))
        for at in range(0, len(data), FRAME * 2):
            if not self.p.audio_backend.is_capturing():
                break
            self.p.audio_backend.emit_capture(data[at:at + FRAME * 2])
            await asyncio.sleep(0)
        if until is not None:
            await self.rig.until(lambda: self.state == until)
        return turn_id

    def only(self, *names: str) -> None:
        """Only these actions can run."""
        why_not = self.w._why_not
        self.w._why_not = lambda n: why_not(n) if n in names else "unavailable"  # type: ignore[method-assign]

    async def until_moving(self) -> None:
        await self.rig.until(
            lambda: self.p.flipper_left.moving or self.p.flipper_right.moving)

    # ---- seeing ----

    @property
    def state(self) -> str:
        return self.rig.services.robot.state

    @property
    def routines(self):  # noqa: ANN201
        return self.rig.services.routines

    def serial(self) -> list[str]:
        """What went to the screen since the start."""
        return list(self.p.serial_backend.written())[self._serial_before:]

    def done(self, turn_id: str) -> dict[str, Any]:
        [done] = self.rig.of("routine.done", turn_id)
        return done

    def ended(self, turn_id: str) -> tuple[str, str | None, bool]:
        """Outcome, reason, and whether the button light cue played."""
        done = self.done(turn_id)
        return done["outcome"], done.get("reason"), self.cued()

    def cued(self) -> bool:
        duties = list(self.p.gpio_pwm_backend.get_duty_history(LED_PIN))
        return any(a == 0.0 and b == 1.0 for a, b in zip(duties, duties[1:], strict=False))

    async def lines(self) -> list[tuple[str, dict[str, Any]]]:
        return [(x["event"], x["data"]) for x in await self.rig.log_lines()
                if x["service"] == "routine"]

    async def actions(self) -> list[str]:
        return [d["action"] for e, d in await self.lines() if e == "action_start"]

    def at_rest(self) -> bool:
        return not (self.p.flipper_left.moving or self.p.flipper_right.moving)


@pytest.fixture(autouse=True)
def quick_probe(monkeypatch) -> None:
    async def _no_answer(self: CydBridge, **_: Any) -> bool:
        return self._probe_failed("test")

    monkeypatch.setattr(CydBridge, "probe_push_support", _no_answer)


@asynccontextmanager
async def running(tmp_path: Path, **times: Any) -> AsyncIterator[Robot]:
    with FakeOllama() as fake, FakeStt() as stt, FakeTts() as tts:
        dispatcher, bus, store = Dispatcher(), EventBus(), StateStore(tmp_path)
        p = await setup(dispatcher, bus, backend="fake", state=store)
        w = Waiting.of(p, rng=random.Random(7), **{**SHORT, **times})
        rig = await Rig(
            tmp_path, fake, state=store, dispatcher=dispatcher, bus=bus,
            voice_settings=VoiceSettings(stt_uri=stt.uri, tts_uri=tts.uri),
            voice_io=VoiceIO.of(p), waiting=w,
        ).start()
        p.stop_answer = rig.services.stop_answer
        p.voice_busy = rig.services.robot.voice_busy
        p.routines = rig.services.routines
        await rig.until(lambda: rig.chat.voice.tts.ready and rig.chat.voice.stt.ready)
        try:
            yield Robot(rig, p, w, fake, stt, tts)
        finally:
            await rig.stop()
            await p.stop()


@pytest.fixture
async def robot(tmp_path) -> AsyncIterator[Robot]:
    async with running(tmp_path) as r:
        yield r


@pytest.fixture
def make_pool() -> Callable[[int], Pool]:
    return lambda seed: Pool(ACTIONS, random.Random(seed))


# ---- the numbers and the pool, by themselves ----


class TestNumbers:
    def test_as_decided(self) -> None:
        assert (waiting.FIRST_S, waiting.GAP_S, waiting.MAX_S) == ((2.5, 3.5), (4.0, 6.0), 240.0)
        assert BLUE == waiting.SIGNAL_RING and waiting.SIGNAL_FACE == "THINKING"
        assert waiting.EXCITED_RING == {"r": 150, "g": 0, "b": 70}
        assert (waiting.EXCITED_S, waiting.RAINBOW_S, waiting.RAINBOW_TURN_MS) == (2.5, 2.5, 2500)
        # S7-32: both at full speed, opposite ways, 0.4 s out and 0.4 s back.
        assert waiting.FLIPPERS_OUT == {"left": 1.0, "right": -1.0}
        assert waiting.FLIPPERS_BACK == {"left": -1.0, "right": 1.0}
        assert (waiting.FLIPPERS_OUT_S, waiting.FLIPPERS_BACK_S) == (0.4, 0.4)
        # S7-31, S7-33, S7-35: the right one at full speed, 0.5 s each way, twice.
        assert (waiting.WAVE_OUT, waiting.WAVE_BACK) == ({"right": 1.0}, {"right": -1.0})
        assert (waiting.WAVE_OUT_S, waiting.WAVE_BACK_S, waiting.WAVE_TIMES) == (0.5, 0.5, 2)
        assert (waiting.CUE_DARK_S, waiting.CUE_FULL_S) == (0.15, 0.7)

    def test_locks(self) -> None:
        cyd = {v for v in curated_cyd_verbs() if v != "cyd.bright"}
        assert cyd | {
            "flipper.left", "flipper.right", "flipper.m3", "servo.hold", "servo.calibrate",
            "servo.calibration.reset", "ring.mode", "ring.off", "button_led", "cyd.raw",
        } == LOCKS


class TestPool:
    @staticmethod
    def _draw(
        pool: Pool, count: int, can_run: Callable[[str], bool] = lambda _n: True
    ) -> list[str]:
        out = []
        for _ in range(count):
            name = pool.pick(can_run)
            assert name is not None
            pool.used(name)
            out.append(name)
        return out

    @pytest.mark.parametrize("seed", range(20))
    def test_each_once_before_any_repeat(self, seed, make_pool) -> None:
        drawn = self._draw(make_pool(seed), 40)
        for at in range(0, 40, 4):
            assert sorted(drawn[at:at + 4]) == sorted(ACTIONS)
        assert all(a != b for a, b in zip(drawn, drawn[1:], strict=False))

    def test_picking_without_using_changes_nothing(self, make_pool) -> None:
        pool = make_pool(1)
        assert pool.pick(lambda _n: True) == pool.pick(lambda _n: True)

    def test_a_skipped_one_stays_in(self, make_pool) -> None:
        pool = make_pool(3)
        no_flippers = lambda n: n not in ("flippers", "wave")   # noqa: E731
        assert sorted(self._draw(pool, 2, no_flippers)) == ["excited", "rainbow"]
        assert sorted(self._draw(pool, 2)) == ["flippers", "wave"]   # a later wait

    def test_a_new_round_when_only_skipped_ones_are_left(self, make_pool) -> None:
        drawn = self._draw(make_pool(3), 8, lambda n: n not in ("flippers", "wave"))
        assert Counter(drawn) == {"excited": 4, "rainbow": 4}
        assert all(a != b for a, b in zip(drawn, drawn[1:], strict=False))

    @pytest.mark.parametrize("seed", range(10))
    def test_only_asks_until_one_can_run(self, seed, make_pool) -> None:
        """An action whose turn never came isn't logged as skipped."""
        asked: list[str] = []

        def _can_run(name: str) -> bool:
            asked.append(name)
            return name in ("excited", "rainbow")

        pool = make_pool(seed)
        name = pool.pick(_can_run)
        assert asked[-1] == name and not set(asked[:-1]) & {"excited", "rainbow"}

    def test_nothing_can_run(self, make_pool) -> None:
        assert make_pool(1).pick(lambda _n: False) is None

    def test_the_only_one_may_repeat(self, make_pool) -> None:
        assert self._draw(make_pool(1), 3, lambda n: n == "wave") == ["wave"] * 3

    def test_reset_is_a_fresh_round(self, make_pool) -> None:
        pool = make_pool(5)
        self._draw(pool, 2)
        pool.reset()
        assert sorted(self._draw(pool, 4)) == sorted(ACTIONS)


# ---- off, and the start ----


async def test_switch_off_does_nothing(robot) -> None:
    await robot.rig.ok("research.set", measure=True)
    robot.fake.first_delay = 0.4
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.until(lambda: robot.state == "thinking")
    assert (await robot.rig.ok("ring.mode", mode="solid", params=YELLOW))["mode"] == "solid"
    await robot.rig.ok("flipper.left", speed=0.2)
    await robot.rig.ok("flipper.left.stop")
    await robot.rig.done(turn_id)
    await robot.idle()
    assert not [e for e in robot.rig.events if e.topic.startswith("routine.")]
    assert robot.serial() == [] and await robot.lines() == [] and not robot.cued()


async def test_typed_starts_after_chat_turn(robot) -> None:
    await robot.waiting_on()
    turn_id = await robot.wait_for_answer()
    topics = [e.topic for e in robot.rig.events]
    assert topics.index("chat.turn") < topics.index("routine.started")
    [started] = robot.rig.of("routine.started")
    assert started["turn_id"] == turn_id and started["routine"] == "waiting"
    assert started["locks"] == sorted(LOCKS)
    assert await robot.rig.ok("routine.status") == {"routine": started}
    await robot.rig.ok("chat.stop")
    assert await robot.rig.ok("routine.status") == {"routine": None}


async def test_spoken_starts_at_transcribing(robot) -> None:
    await robot.waiting_on()
    robot.stt.mode = "stall"
    turn_id = await robot.ask_aloud(until="transcribing")
    await robot.rig.until(lambda: robot.rig.of("routine.started", turn_id))
    assert not robot.rig.of("chat.turn")
    seen = [(e.topic, e.data.get("state")) for e in robot.rig.events]
    assert seen.index(("robot.state", "transcribing")) < seen.index(("routine.started", None))
    await robot.rig.ok("chat.stop")
    assert robot.ended(turn_id) == ("stopped", "stopped_by_user", False)


async def test_nothing_said_never_starts(robot) -> None:
    await robot.waiting_on()
    turn_id = await robot.ask_aloud(words=False)
    await robot.rig.ok("chat.listen.stop")      # a second press ends the question
    await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id), 8.0)
    assert robot.rig.of("chat.listen.done", turn_id)[0]["outcome"] == "nothing"
    assert robot.rig.of("routine.started") == []


async def test_one_spoken_question_is_one_run(robot) -> None:
    await robot.waiting_on()
    turn_id = await robot.ask_aloud()
    await robot.rig.until(lambda: robot.rig.of("chat.done", turn_id), 8.0)
    await robot.idle()
    assert len(robot.rig.of("routine.started", turn_id)) == 1


@pytest.mark.parametrize("at_start", [True, False])
async def test_the_switch_counts_as_it_was_at_the_start(robot, at_start) -> None:
    await robot.rig.ok("research.set", waiting=at_start)
    robot.fake.mode = "stall"
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.ok("research.set", waiting=not at_start)
    await asyncio.sleep(0.2)
    assert bool(robot.rig.of("routine.started", turn_id)) is at_start
    assert robot.rig.of("routine.done", turn_id) == []
    await robot.rig.ok("chat.stop")


async def test_a_second_start_is_skipped(robot, caplog) -> None:
    await robot.waiting_on()
    turn_id = await robot.wait_for_answer()
    tlog = robot.rig.research.turn_log("another")
    assert robot.routines.start(robot.w, "another", tlog) is False
    assert "not started" in caplog.text
    assert [d["turn_id"] for d in robot.rig.of("routine.started")] == [turn_id]
    await robot.rig.ok("chat.stop")


# ---- order ----


async def test_the_signal_comes_first_and_again_after_excited(robot) -> None:
    await robot.waiting_on(measure=True)
    robot.only("excited")
    await robot.wait_for_answer()
    await robot.rig.until(lambda: robot.serial().count("show:EXCITED") >= 2)
    await robot.rig.ok("chat.stop")
    serial = robot.serial()
    assert serial[:3] == ["show:THINKING", "show:EXCITED", "show:THINKING"]
    assert serial[-1] == "show:off" and serial.count("show:off") == 1
    modes = robot.rig.of("ring.mode")
    assert modes[0] == {"mode": "pulse", "params": BLUE}
    assert modes[1] == {"mode": "solid", "params": {"r": 150, "g": 0, "b": 70}}
    assert modes[2] == {"mode": "pulse", "params": BLUE}


async def test_the_pulse_comes_back_after_the_rainbow(robot) -> None:
    """Only the pulse: THINKING is still on the screen (S7-50)."""
    await robot.waiting_on()
    robot.only("rainbow")
    await robot.wait_for_answer()
    # A second rainbow: whatever was sent after the first one is there by now.
    await robot.rig.until(lambda: len(robot.rig.of("ring.mode")) >= 4)
    await robot.rig.ok("chat.stop")
    assert robot.serial() == ["show:THINKING", "show:off"]
    modes = robot.rig.of("ring.mode")
    assert modes[1] == {"mode": "rainbow", "params": {"period_ms": 2500}}
    assert modes[2] == {"mode": "pulse", "params": BLUE}


@pytest.mark.parametrize("action", ["flippers", "wave"])
async def test_a_flipper_action_sends_the_signal_only_once(robot, action) -> None:
    await robot.waiting_on(measure=True)
    robot.only(action)
    await robot.wait_for_answer()
    while len(await robot.actions()) < 2:
        await asyncio.sleep(0.01)
    modes = robot.rig.of("ring.mode")
    await robot.rig.ok("chat.stop")
    assert robot.serial() == ["show:THINKING", "show:off"]
    assert modes == [{"mode": "pulse", "params": BLUE}]


async def test_real_times_between_actions(robot) -> None:
    """No action before 2.5 s, then 4 to 6 s from start to start. On a clock that
    jumps, so the test doesn't take half a minute."""
    loop = asyncio.get_running_loop()
    now, began = loop.time(), loop.time()
    at: list[float] = []
    robot.w.first_s, robot.w.gap_s = waiting.FIRST_S, waiting.GAP_S
    real_sleep = asyncio.sleep

    class _Run:
        def line(self, *_a: Any) -> None: ...

    async def _action(_run: Any) -> None:
        nonlocal now
        at.append(now - began)
        now += 2.5                         # the longest action
        if len(at) == 8:
            raise asyncio.CancelledError

    async def _sleep(seconds: float) -> None:
        nonlocal now
        now += max(0.0, seconds)
        await real_sleep(0)

    robot.w._one_action = _action          # type: ignore[method-assign]
    jumping = type("L", (), {"time": staticmethod(lambda: now)})
    with pytest.MonkeyPatch.context() as m:
        m.setattr(waiting.asyncio, "get_running_loop", lambda: jumping)
        m.setattr(waiting.asyncio, "sleep", _sleep)
        async def _quiet() -> None: ...
        m.setattr(robot.w, "_signal", _quiet)
        with pytest.raises(asyncio.CancelledError):
            await robot.w.play(_Run())     # type: ignore[arg-type]
    assert 2.5 <= at[0] <= 3.5
    assert all(4.0 <= b - a <= 6.0 for a, b in zip(at, at[1:], strict=False))


async def test_the_pool_carries_on_across_questions(robot) -> None:
    await robot.waiting_on(measure=True)
    for _ in range(4):
        before = len(await robot.actions())
        await robot.wait_for_answer()
        for _ in range(200):
            if len(await robot.actions()) >= before + 2:
                break
            await asyncio.sleep(0.01)
        await robot.rig.ok("chat.stop")
        await robot.idle()
    drawn = await robot.actions()
    assert sorted(drawn[:4]) == sorted(ACTIONS)
    assert all(a != b for a, b in zip(drawn, drawn[1:], strict=False))


async def test_a_new_participant_starts_a_fresh_pool(robot) -> None:
    robot.w.pool._left, robot.w.pool._last = ["wave"], "rainbow"
    await robot.rig.ok("research.set", participant="P08")
    assert robot.w.pool._left == [] and robot.w.pool._last is None


# ---- every way it ends ----


class TestEnds:
    async def test_first_sound(self, robot) -> None:
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        robot.fake.first_delay = 0.3
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.until(lambda: robot.rig.of("robot_speech.started", turn_id))
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert robot.state == "speaking"         # long before the last sound
        await robot.idle()
        assert robot.ended(turn_id) == ("done", "first_sound", True)

    async def test_first_text_when_it_is_not_read_aloud(self, robot) -> None:
        await robot.waiting_on()
        robot.fake.mode, robot.fake.first_delay = "stall_after", 0.3
        robot.fake.stall_after_chunks = 12
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.until(lambda: robot.rig.of("chat.delta", turn_id))
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert robot.rig.of("chat.done", turn_id) == []
        assert robot.ended(turn_id)[:2] == ("done", "first_text")
        await robot.rig.ok("chat.stop")
        await robot.rig.until(robot.cued)

    async def test_muted_speaker_counts_the_first_text(self, robot) -> None:
        """Before the first whole sentence, when S6-11 decides (B3.4)."""
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        await robot.rig.ok("audio.mute", muted=True)
        robot.fake.mode, robot.fake.stall_after_chunks = "stall_after", 4
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.until(lambda: robot.rig.of("chat.delta", turn_id))
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert robot.rig.chat._turn.not_spoken is None      # S6-11 hasn't decided yet
        await robot.rig.until(robot.cued)
        assert robot.ended(turn_id) == ("done", "first_text", True)
        await robot.rig.ok("chat.stop")

    async def test_muted_at_the_first_sentence(self, robot) -> None:
        """Muted after the first text was shown, before the first sentence."""
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        robot.fake.answer = "one two three four five six. And more text here."
        robot.fake.mode, robot.fake.slow_delay = "slow", 0.4
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.until(lambda: robot.rig.of("chat.delta", turn_id), 4.0)
        assert robot.rig.of("routine.done", turn_id) == []
        await robot.rig.ok("audio.mute", muted=True)
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id), 6.0)
        assert robot.ended(turn_id)[:2] == ("done", "first_text")
        await robot.rig.ok("chat.stop")

    async def test_speech_fails_before_any_sound(self, robot) -> None:
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        robot.tts.mode = "fail"
        robot.fake.mode, robot.fake.stall_after_chunks = "stall_after", 12
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        # By the failure itself, not by the next piece of text.
        assert len(robot.rig.of("chat.delta", turn_id)) == 1
        assert robot.rig.of("robot_speech.done", turn_id)[0]["outcome"] == "failed"
        assert robot.ended(turn_id)[:2] == ("done", "first_text")
        await robot.rig.ok("chat.stop")

    async def test_found_muted_with_text_showing(self, robot) -> None:
        """By the mute itself, not by the next piece of text."""
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        turn_id = await robot.wait_for_answer()
        chat = robot.rig.chat
        chat._turn.next_index = 1
        await robot.rig.ok("audio.mute", muted=True)
        await chat._say(chat._turn, "A sentence.")
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert robot.ended(turn_id)[:2] == ("done", "first_text")
        await robot.rig.ok("chat.stop")

    @pytest.mark.parametrize("how", ["chat.stop", "robot.stop_all"])
    async def test_stopped(self, robot, how) -> None:
        await robot.waiting_on()
        turn_id = await robot.wait_for_answer()
        await robot.rig.ok(how)
        assert robot.ended(turn_id) == ("stopped", "stopped_by_user", False)

    async def test_held_press(self, robot) -> None:
        await robot.waiting_on()
        turn_id = await robot.wait_for_answer()
        await robot.rig.chat.button_stop(turn_id)
        assert robot.ended(turn_id) == ("stopped", "stopped_by_user", False)

    async def test_stop_play_while_the_robot_is_about_to_speak(self, robot) -> None:
        """The voice turn owns the speaker, and no sound has come out yet."""
        await robot.waiting_on()
        robot.stt.mode = "stall"
        turn_id = await robot.ask_aloud(until="transcribing")
        await robot.rig.until(lambda: robot.rig.of("routine.started", turn_id))
        await robot.rig.ok("audio.stop_play")
        assert robot.ended(turn_id) == ("stopped", "stopped_by_user", False)

    async def test_chat_deleted(self, robot) -> None:
        await robot.waiting_on()
        turn_id = await robot.wait_for_answer()
        [turn] = robot.rig.of("chat.turn", turn_id)
        await robot.rig.ok("chat.delete", id=turn["conversation_id"])
        assert robot.ended(turn_id) == ("stopped", "deleted", False)

    async def test_host_stopping_restores_first(self, robot) -> None:
        await robot.waiting_on()
        await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
        turn_id = await robot.wait_for_answer()
        await robot.rig.services.stop()
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert robot.ended(turn_id) == ("stopped", "restart", False)
        assert (robot.p.ring.current_mode, robot.p.ring.current_params) == ("solid", YELLOW)
        assert robot.serial()[-1] == "show:off"

    async def test_nothing_heard(self, robot) -> None:
        await robot.waiting_on()
        robot.stt.text = ""
        turn_id = await robot.ask_aloud()
        await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id), 8.0)
        assert robot.done(turn_id)["reason"] == "nothing_heard"
        assert robot.done(turn_id)["outcome"] == "stopped"

    async def test_speech_to_text_fails(self, robot) -> None:
        await robot.waiting_on()
        robot.stt.mode = "fail"
        turn_id = await robot.ask_aloud()
        await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id), 8.0)
        assert robot.ended(turn_id) == ("stopped", "listen_failed", False)

    @pytest.mark.parametrize("mode", ["404", "down", "cut"])
    async def test_answer_failed(self, robot, mode) -> None:
        await robot.waiting_on()
        robot.fake.mode, robot.fake.cut_after_chunks = mode, 0
        turn_id = (await robot.rig.send())["turn_id"]
        assert (await robot.rig.done(turn_id))["outcome"] == "failed"
        assert robot.ended(turn_id) == ("stopped", "answer_failed", False)

    async def test_broken_routine(self, robot) -> None:
        await robot.waiting_on()

        async def _bug() -> None:
            raise RuntimeError("a bug in an action")

        robot.w._do = dict.fromkeys(ACTIONS, _bug)
        robot.fake.first_delay = 0.4
        turn_id = (await robot.rig.send())["turn_id"]
        assert (await robot.rig.done(turn_id))["outcome"] == "done"     # it still arrives
        assert robot.ended(turn_id) == ("failed", "error", False)
        assert robot.serial()[-1] == "show:off" and robot.p.ring.current_mode == "off"

    async def test_time_is_up(self, tmp_path) -> None:
        async with running(tmp_path, max_s=0.2) as robot:
            await robot.waiting_on()
            turn_id = await robot.wait_for_answer()
            await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
            assert robot.state == "thinking"           # the answer may still come
            assert robot.ended(turn_id) == ("timeout", None, False)
            assert robot.rig.of("routine.done", turn_id)[0].keys() >= {"run_id", "turn_id"}
            await robot.rig.ok("ring.mode", mode="off")        # free again
            await robot.rig.ok("chat.stop")

    @pytest.mark.parametrize(("answer", "ended"), [
        ("...", ("done", "first_text", True)),
        ("", ("stopped", "answer_failed", False)),
    ])
    async def test_nothing_to_say_aloud(self, robot, answer, ended) -> None:
        await robot.waiting_on()
        await robot.rig.ok("settings.set", speak_typed=True)
        robot.fake.answer = answer
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.done(turn_id)
        assert robot.done(turn_id)["outcome"] == ended[0]
        assert robot.done(turn_id)["reason"] == ended[1]
        if ended[2]:
            await robot.rig.until(robot.cued)
        else:
            assert not robot.cued()

    async def test_a_quick_answer(self, robot) -> None:
        """The signal, no action, the cue. Too short for a chat.delta."""
        robot.w.first_s = (5.0, 5.0)
        await robot.waiting_on(measure=True)
        robot.fake.answer = "Yes"
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.done(turn_id)
        await robot.rig.until(robot.cued)
        assert robot.rig.of("chat.delta") == []
        assert robot.ended(turn_id) == ("done", "first_text", True)
        assert await robot.actions() == []
        assert robot.serial() == ["show:THINKING", "show:off"]


async def test_it_ends_before_the_robot_is_idle(robot) -> None:
    await robot.waiting_on()
    robot.fake.first_delay = 0.2
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.done(turn_id)
    await robot.idle()
    seen = [(e.topic, e.data.get("state")) for e in robot.rig.events]
    assert seen.index(("routine.done", None)) < seen.index(("robot.state", "idle"))


async def test_the_first_sound_does_not_wait(robot) -> None:
    """A ring that takes 0.6 s to change doesn't hold up the speech."""
    await robot.waiting_on()
    await robot.rig.ok("settings.set", speak_typed=True)
    set_mode, slow = robot.p.ring.set_mode, False

    async def _slow(*args: Any) -> None:
        if slow:
            await asyncio.sleep(0.6)
        await set_mode(*args)

    robot.p.ring.set_mode = _slow                 # type: ignore[method-assign]
    robot.fake.first_delay = 0.2
    robot.tts.seconds = 1.5
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.until(lambda: robot.rig.of("routine.started", turn_id))
    slow = True
    await robot.rig.until(lambda: robot.rig.of("robot_speech.started", turn_id))
    heard = time.perf_counter()
    assert robot.rig.of("routine.done", turn_id) == []    # still putting things back
    await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
    assert time.perf_counter() - heard > 0.3
    assert robot.state == "speaking"
    await robot.idle()
    topics = [e.topic for e in robot.rig.events]
    assert topics.index("robot_speech.started") < topics.index("routine.done")


async def test_stop_while_speaking_is_not_slowed_by_the_cleanup(robot) -> None:
    await robot.waiting_on()
    await robot.rig.ok("settings.set", speak_typed=True)
    set_mode, slow = robot.p.ring.set_mode, False

    async def _slow(*args: Any) -> None:
        if slow:
            await asyncio.sleep(0.6)
        await set_mode(*args)

    robot.p.ring.set_mode = _slow                 # type: ignore[method-assign]
    robot.tts.seconds = 5.0
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.until(lambda: robot.rig.of("routine.started", turn_id))
    slow = True
    await robot.rig.until(lambda: robot.rig.of("robot_speech.started", turn_id))
    stop = asyncio.create_task(robot.rig.ok("chat.stop"))
    began = time.perf_counter()
    await robot.rig.until(lambda: not robot.p.audio.is_playing)
    assert time.perf_counter() - began < 0.4
    await stop


# ---- everything comes back (W8) ----


@pytest.mark.parametrize("before", [
    ("off", {}), ("solid", YELLOW), ("pulse", {"rgb": [0, 80, 255], "period_ms": 900}), None,
])
async def test_the_ring_comes_back(robot, before) -> None:
    if before is not None:
        await robot.rig.ok("ring.mode", mode=before[0], params=before[1])
    await robot.waiting_on()
    await robot.wait_for_answer()
    await robot.rig.until(lambda: robot.p.ring.current_mode == "pulse"
                          and robot.p.ring.current_params == BLUE)
    await asyncio.sleep(0.4)
    await robot.rig.ok("chat.stop")
    expected = before or ("off", {})
    assert (robot.p.ring.current_mode, robot.p.ring.current_params) == expected
    assert robot.rig.of("ring.mode")[-1] == {"mode": expected[0], "params": expected[1]}


@pytest.mark.parametrize(("mode", "params"), [
    ("off", {}), ("on", {"duty": 0.4}), ("breathe", {"period_ms": 1500}),
])
async def test_the_button_light_comes_back(robot, mode, params) -> None:
    await robot.rig.ok("button_led", mode=mode, params=params)
    await robot.waiting_on()
    robot.fake.first_delay = 0.3
    await robot.rig.until(lambda: robot.rig.of("button_led.state"))
    events = len(robot.rig.of("button_led.state"))
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.done(turn_id)
    await robot.rig.until(robot.cued)
    await asyncio.sleep(waiting.CUE_DARK_S + waiting.CUE_FULL_S + 0.2)
    led = robot.p.button_led
    assert (led.current_mode, led._current_params) == (mode, params)
    if mode != "breathe":
        assert await robot.p.gpio_pwm_backend.get_duty(LED_PIN) == params.get("duty", 0.0)
    else:
        assert led._task is not None and not led._task.done()
    assert len(robot.rig.of("button_led.state")) == events     # the cue stays hidden


async def test_a_later_cue_replaces_the_flash(robot) -> None:
    led = robot.p.button_led
    await led.cue_flash(0.1, 5.0)
    await asyncio.sleep(0.05)
    await led.cue_blink()
    await asyncio.sleep(button_led_module.BLINKS * button_led_module.BLINK_S * 2 + 0.2)
    assert led._cue is False
    duties = robot.p.gpio_pwm_backend.get_duty_history(LED_PIN)
    assert list(duties).count(1.0) == button_led_module.BLINKS   # the flash never got to full


# ---- in the middle of a flipper action ----


async def test_the_answer_stops_a_flipper_where_it_is(tmp_path) -> None:
    async with running(tmp_path, flippers_s=(5.0, 5.0)) as robot:
        await robot.waiting_on(measure=True)
        robot.only("flippers")
        turn_id = await robot.wait_for_answer()
        await robot.until_moving()
        robot.drives.clear()
        began = time.perf_counter()
        robot.routines.end("first_text", turn_id)
        await robot.rig.until(robot.at_rest)
        assert time.perf_counter() - began < 0.2
        await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
        assert all(speed == 0 for _, speed in robot.drives)       # no move back
        assert ("action_end", {"action": "flippers", "how": "cut"}) in await robot.lines()
        await robot.rig.ok("chat.stop")


@pytest.mark.parametrize("how", ["chat.stop", "robot.stop_all"])
@pytest.mark.parametrize("action", ["flippers", "wave"])
async def test_stops_are_final(tmp_path, how, action) -> None:
    async with running(tmp_path, flippers_s=(0.3, 0.3), wave_s=(0.3, 0.3)) as robot:
        await robot.waiting_on()
        robot.only(action)
        turn_id = await robot.wait_for_answer()
        await robot.until_moving()
        result = await robot.rig.ok(how)
        assert robot.at_rest()
        if how == "robot.stop_all":
            assert result["stopped"][0] == "routine" and "chat" in result["stopped"]
        sent = len(robot.drives)
        await asyncio.sleep(0.8)
        assert robot.drives[sent:] == []
        assert robot.at_rest() and robot.ended(turn_id)[0] == "stopped"


async def test_stop_all_leaves_the_ring_dark(robot) -> None:
    await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
    await robot.waiting_on()
    await robot.wait_for_answer()
    stopped = (await robot.rig.ok("robot.stop_all"))["stopped"]
    assert stopped == ["routine", "chat", "ring"]
    assert robot.p.ring.current_mode == "off"


async def test_stop_all_without_a_routine(robot) -> None:
    assert await robot.rig.ok("robot.stop_all") == {"stopped": []}


# ---- someone else's flippers (S7-08) ----


@pytest.mark.parametrize("what", ["turning", "held"])
async def test_a_used_flipper_is_left_alone(robot, what) -> None:
    if what == "turning":
        await robot.rig.ok("flipper.left", speed=0.3)
    else:
        await robot.rig.ok("servo.hold", id="left")
    robot.drives.clear()
    await robot.waiting_on(measure=True)
    await robot.wait_for_answer()
    await asyncio.sleep(0.7)
    assert robot.drives == []
    if what == "turning":
        assert robot.p.flipper_left.current_speed == 0.3
    else:
        assert "left" in robot.p.servo_backend.holding()
    await robot.rig.ok("chat.stop")
    assert robot.drives == []                        # also not at the end
    lines = await robot.lines()
    skipped = [d for e, d in lines if e == "action_skipped"]
    assert {d["action"] for d in skipped} <= {"flippers", "wave"} and skipped
    assert {d["why"] for d in skipped} == {"flipper_moving"}
    ran = [d["action"] for e, d in lines if e == "action_start"]
    assert set(ran) == {"excited", "rainbow"} and len(ran) >= 4   # the next one, at once


async def test_a_console_stop_ends_flipper_actions(tmp_path) -> None:
    async with running(tmp_path, flippers_s=(5.0, 5.0), wave_s=(5.0, 5.0)) as robot:
        await robot.waiting_on(measure=True)
        robot.w.pool._left = ["flippers", "excited", "wave", "rainbow"]
        await robot.wait_for_answer()
        await robot.until_moving()
        assert (await robot.rig.ok("flipper.stop_all"))["stopped"]
        assert robot.at_rest()
        sent = len(robot.drives)
        await asyncio.sleep(0.8)
        assert all(speed == 0 for _, speed in robot.drives[sent:])
        assert robot.at_rest()
        await robot.rig.ok("chat.stop")
        lines = await robot.lines()
        assert ("action_end", {"action": "flippers", "how": "cut"}) in lines
        assert {d["why"] for e, d in lines if e == "action_skipped"} == {"flipper_stopped"}
        assert set([d["action"] for e, d in lines if e == "action_start"][1:]) == {
            "excited", "rainbow"}


@pytest.mark.parametrize(("verb", "args"), [
    ("flipper.left.stop", {}), ("flipper.stop_all", {}), ("flipper.right", {"speed": 0}),
])
async def test_each_flipper_stop_counts(robot, verb, args) -> None:
    await robot.waiting_on(measure=True)
    await robot.wait_for_answer()
    await robot.rig.ok(verb, **args)
    await asyncio.sleep(0.6)
    await robot.rig.ok("chat.stop")
    assert not set(await robot.actions()) & {"flippers", "wave"}


async def test_the_next_wait_may_use_them_again(robot) -> None:
    await robot.waiting_on(measure=True)
    await robot.wait_for_answer()
    await robot.rig.ok("flipper.stop_all")
    await robot.rig.ok("chat.stop")
    await robot.idle()
    robot.only("wave")
    await robot.wait_for_answer()
    await robot.until_moving()
    await robot.rig.ok("chat.stop")


# ---- the lock (S7-09) ----

REFUSED: dict[str, dict[str, Any]] = {
    "flipper.left": {"speed": 0.5}, "flipper.right": {"speed": -0.1, "ramp_ms": 100},
    "flipper.m3": {"speed": 0.5}, "servo.hold": {"id": "left"},
    "servo.calibrate": {"id": "left", "null_us": 1480}, "servo.calibration.reset": {},
    "ring.mode": {"mode": "off"}, "ring.off": {}, "button_led": {"mode": "on"},
    "cyd.raw": {"line": "mood:HAPPY"}, "cyd.mood": {"value": "HAPPY"},
    "cyd.mood_cycle": {"value": "on"},
    **{v: {"value": "x"} for v in curated_cyd_verbs()
       if v not in ("cyd.bright", "cyd.mood", "cyd.mood_cycle")},
}
ALLOWED: dict[str, dict[str, Any]] = {
    "flipper.left": {"speed": 0}, "flipper.right": {"speed": 0.0},
    "flipper.left.stop": {}, "flipper.right.stop": {}, "flipper.m3.stop": {},
    "flipper.stop_all": {}, "servo.hold.stop": {}, "servo.calibration": {},
    "cyd.bright": {"value": "50"}, "audio.volume": {"percent": 40}, "audio.mute": {"muted": False},
    "audio.mic_mute": {"muted": False}, "audio.stop_play": {}, "audio.capture.stop": {},
    "ring.status": {}, "ring.modes": {}, "peripherals.status": {}, "settings.get": {},
    "research.status": {}, "system.power_status": {}, "chat.status": {}, "routine.status": {},
}


async def test_the_lock(robot) -> None:
    assert set(REFUSED) == LOCKS
    robot.w.first_s = (30.0, 30.0)
    await robot.waiting_on()
    turn_id = await robot.wait_for_answer()
    for verb, args in REFUSED.items():
        ack = await robot.rig.cmd(verb, **args)
        assert (ack.code, ack.message) == (
            ErrorCode.PERIPHERAL_BUSY, "The robot is answering"), verb
    for verb, args in ALLOWED.items():
        assert (await robot.rig.cmd(verb, **args)).ok, verb
    assert (await robot.rig.cmd("ring.mode")).code == ErrorCode.INVALID_ARGS
    assert robot.serial()[:1] == ["show:THINKING"]
    assert [x for x in robot.serial() if x not in ("show:THINKING", "bright:50")] == []
    assert robot.state == "thinking" and robot.rig.of("routine.done", turn_id) == []

    # Free as soon as routine.done is out.
    robot.routines.end("first_text", turn_id)
    async with robot.rig.bus.subscribe() as queue:
        while (await queue.get()).topic != "routine.done":
            pass
        assert (await robot.rig.cmd("ring.mode", mode="solid", params=YELLOW)).ok
        assert (await robot.rig.cmd("cyd.mood", value="HAPPY")).ok
    await robot.rig.ok("chat.stop")
    assert robot.p.ring.current_mode == "solid"    # nothing puts the old light back now


async def test_free_at_the_moment_routine_done_goes_out(robot, monkeypatch) -> None:
    publish, acks = robot.rig.bus.publish, []

    async def _then_command(event: Any) -> None:
        await publish(event)
        if event.topic == "routine.done":
            acks.append(await robot.rig.cmd("ring.off"))
            acks.append(await robot.rig.cmd("routine.status"))

    monkeypatch.setattr(robot.rig.bus, "publish", _then_command)
    await robot.waiting_on()
    await robot.wait_for_answer()
    await robot.rig.ok("chat.stop")
    assert [a.ok for a in acks] == [True, True]
    assert acks[1].result == {"routine": None}


async def test_locked_while_it_is_still_putting_things_back(robot) -> None:
    await robot.waiting_on()
    turn_id = await robot.wait_for_answer()
    restore, go = robot.w.restore, asyncio.Event()

    async def _slow() -> None:
        await go.wait()
        await restore()

    robot.w.restore = _slow                       # type: ignore[method-assign]
    robot.routines.end("first_text", turn_id)
    await asyncio.sleep(0.1)
    assert (await robot.rig.cmd("ring.off")).code == ErrorCode.PERIPHERAL_BUSY
    go.set()
    await robot.rig.until(lambda: robot.rig.of("routine.done", turn_id))
    assert (await robot.rig.cmd("ring.off")).ok
    await robot.rig.ok("chat.stop")


@asynccontextmanager
async def served(robot: Robot) -> AsyncIterator[Callable[[], Any]]:
    server = Server(
        robot.rig.dispatcher, robot.rig.bus, TokenAuth(TOKEN), bind="127.0.0.1", port=0,
        motion=robot.p.motion,
    )
    await server.start()
    port = server._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield lambda: websockets.connect(
            f"ws://127.0.0.1:{port}/", subprotocols=["bearer", TOKEN])   # type: ignore[list-item]
    finally:
        await server.stop()


async def _call(ws: Any, verb: str, **args: Any) -> dict[str, Any]:
    await ws.send(json.dumps({"type": "cmd", "id": verb, "verb": verb, "args": args}))
    while True:
        message = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if message["type"] == "ack" and message["id"] == verb:
            return message


async def test_closing_the_asking_console(tmp_path) -> None:
    async with running(tmp_path, flippers_s=(0.6, 0.6)) as robot, served(robot) as connect:
        await robot.waiting_on(measure=True)
        robot.only("flippers")
        robot.fake.mode = "stall"
        async with connect() as ws, connect() as other:
            sent = await _call(ws, "chat.send", text="Why is the sky blue?")
            turn_id = sent["result"]["turn_id"]
            assert (await _call(other, "ring.off"))["code"] == "PERIPHERAL_BUSY"   # locked too
            await robot.until_moving()
            assert robot.p.motion.owned() == {}
            await ws.close()
            await asyncio.sleep(0.2)
            assert not robot.at_rest()
            await robot.rig.until(lambda: robot.p.flipper_left.current_speed == -1.0)
            assert robot.rig.of("routine.done", turn_id) == []
        await robot.rig.ok("chat.stop")


async def test_a_closing_console_can_still_stop_its_flipper(robot) -> None:
    """The stop the host sends for a closed connection isn't refused."""
    async with served(robot) as connect:
        ws = await connect()
        assert (await _call(ws, "flipper.left", speed=0.4))["ok"]
        await robot.waiting_on()
        await robot.wait_for_answer()
        assert robot.p.flipper_left.current_speed == 0.4
        await ws.close()
        await robot.rig.until(robot.at_rest)
        await robot.rig.ok("chat.stop")


async def test_the_owner_is_set_to_none(robot) -> None:
    owner = Owner("tab-a")
    token = current_owner.set(owner)
    try:
        await robot.waiting_on()
        robot.only("wave")
        await robot.wait_for_answer()
    finally:
        current_owner.reset(token)
    await robot.until_moving()
    assert owner not in robot.p.motion.owned().values()
    await robot.rig.ok("chat.stop")


# ---- power ----


@pytest.mark.parametrize("verb", ["system.poweroff", "system.reboot"])
async def test_power_off_mid_wait(tmp_path, verb) -> None:
    async with running(tmp_path, flippers_s=(5.0, 5.0)) as robot:
        await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
        await robot.waiting_on()
        robot.only("flippers")
        turn_id = await robot.wait_for_answer()
        await robot.until_moving()
        assert (await robot.rig.ok(verb, confirm=True, delay_s=30.0))["scheduled"]
        assert robot.ended(turn_id) == ("stopped", "restart", False)
        await robot.rig.done(turn_id)
        await robot.idle()
        assert robot.at_rest() and robot.p.ring.current_mode == "off"
        assert robot.serial()[-1] in ("led:off", "screen:off")      # dark after show:off
        # A question during the countdown starts nothing.
        started = len(robot.rig.of("routine.started"))
        robot.fake.mode = "stall"
        await robot.rig.send()
        await asyncio.sleep(0.2)
        assert len(robot.rig.of("routine.started")) == started
        assert robot.p.ring.current_mode == "off"
        await robot.rig.ok("chat.stop")


async def test_a_refused_power_off_reopens(robot, monkeypatch) -> None:
    failed: list[Any] = []

    async def _request(_action: str, _delay: float, *, on_failure: Any) -> dict:
        failed.append(on_failure)
        return {"scheduled": True}

    monkeypatch.setattr(robot.p.power, "request", _request)
    await robot.waiting_on()
    await robot.rig.ok("system.poweroff", confirm=True)
    assert robot.routines.closed
    await failed[0]("refused")
    assert not robot.routines.closed
    await asyncio.sleep(0.1)     # chat also hears "going down", and stops a turn then
    await robot.wait_for_answer()
    await robot.rig.ok("chat.stop")


# ---- something is broken or missing ----


class TestBroken:
    async def _answered(self, robot: Robot, *, seconds: float = 0.6) -> str:
        await robot.waiting_on(measure=True)
        robot.fake.first_delay = seconds
        turn_id = (await robot.rig.send())["turn_id"]
        assert (await robot.rig.done(turn_id))["outcome"] == "done"
        await robot.idle()
        assert robot.ended(turn_id)[:2] == ("done", "first_text")
        assert robot.at_rest()
        assert (await robot.rig.cmd("button_led", mode="off")).ok       # unlocked
        return turn_id

    async def test_no_ring(self, robot, monkeypatch) -> None:
        monkeypatch.setattr(type(robot.p.ring_backend), "available", False, raising=False)
        await self._answered(robot)
        assert robot.rig.of("ring.mode") == []
        skipped = {(d["action"], d["why"]) for e, d in await robot.lines() if e == "action_skipped"}
        assert skipped == {("rainbow", "unavailable")}
        assert "show:EXCITED" in robot.serial()           # its face still shows

    async def test_no_screen(self, robot, monkeypatch) -> None:
        async def _broken(_line: str) -> None:
            raise OSError("serial port gone")

        monkeypatch.setattr(robot.p.serial_backend, "write_line", _broken)
        await self._answered(robot)
        assert robot.p.ring.current_mode == "off"
        assert {"excited", "rainbow"} <= set(await robot.actions())

    async def test_no_ring_and_no_screen(self, robot, monkeypatch) -> None:
        monkeypatch.setattr(type(robot.p.ring_backend), "available", False, raising=False)
        monkeypatch.setattr(type(robot.p.serial_backend), "available", False, raising=False)
        await self._answered(robot)
        assert set(await robot.actions()) == {"flippers", "wave"}

    async def test_a_flipper_error_skips_that_action(self, robot, monkeypatch) -> None:
        drive = robot.p.servo_backend.set_speed

        async def _broken(servo_id: str, speed: float) -> None:
            if servo_id == "left" and speed != 0:
                raise RuntimeError("servo fault")
            await drive(servo_id, speed)

        monkeypatch.setattr(robot.p.servo_backend, "set_speed", _broken)
        await self._answered(robot)
        lines = await robot.lines()
        assert ("action_skipped", {"action": "flippers", "why": "error"}) in lines
        ran = [d["action"] for e, d in lines if e == "action_end"]
        assert "flippers" not in ran and "wave" in ran
        # Another action ran in its place, at the same moment.
        names = [e for e, _ in lines]
        at = lines.index(("action_skipped", {"action": "flippers", "why": "error"}))
        assert names[at + 1:at + 2] == ["action_start"]

    async def test_cleanup_steps_do_not_depend_on_each_other(self, robot, monkeypatch) -> None:
        async def _broken(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("broken")

        monkeypatch.setattr(robot.p.button_led, "cue_flash", _broken)
        monkeypatch.setattr(robot.w, "stop_moving", _broken)
        await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
        robot.w.first_s = (30.0, 30.0)
        await robot.waiting_on()
        robot.fake.first_delay = 0.2
        turn_id = (await robot.rig.send())["turn_id"]
        await robot.rig.done(turn_id)
        await robot.idle()
        assert robot.done(turn_id)["outcome"] == "done"
        assert (robot.p.ring.current_mode, robot.p.ring.current_params) == ("solid", YELLOW)
        assert robot.serial()[-1] == "show:off"

    async def test_chat_without_the_hardware(self, tmp_path) -> None:
        """No routine was given: the switch does nothing and chat works."""
        with FakeOllama() as fake:
            rig = await Rig(tmp_path, fake).start()
            try:
                await rig.ok("research.set", waiting=True)
                r = await rig.send()
                assert (await rig.done(r["turn_id"]))["outcome"] == "done"
                assert await rig.ok("routine.status") == {"routine": None}
                assert rig.of("routine.started") == []
            finally:
                await rig.stop()


# ---- the screen ----


async def test_thinking_is_a_report_but_not_a_mood(robot) -> None:
    await robot.p.serial_backend.inject("host_face:THINKING")
    await robot.rig.until(lambda: robot.rig.of("cyd.state"))
    assert robot.rig.of("cyd.state")[-1]["mood"] == "THINKING"
    ack = await robot.rig.cmd("cyd.mood", value="THINKING")
    assert ack.code == ErrorCode.INVALID_ARGS
    assert robot.serial() == []


async def test_showing_a_face_records_nothing(robot) -> None:
    before = robot.p.cyd.snapshot()
    await robot.p.cyd.show("THINKING")
    await robot.p.cyd.show_off()
    assert robot.p.cyd.snapshot() == before and robot.rig.of("cyd.state") == []


def test_start_up_sends_show_off() -> None:
    from tests.test_registry import OLD_FIRMWARE_STARTUP

    assert OLD_FIRMWARE_STARTUP[-4:] == ("screen:on", "resume", "show:off", "report")


# ---- the rainbow ----


async def test_rainbow_is_a_ring_mode(robot) -> None:
    assert "rainbow" in (await robot.rig.ok("ring.modes"))["modes"]
    await robot.rig.ok("ring.mode", mode="rainbow", params={"period_ms": 1000})
    await asyncio.sleep(0.05)
    first = await robot.p.ring_backend.get_frame()
    assert len(set(first)) > 8                                     # many colours at once
    assert max(max(c.r, c.g, c.b) for c in first) == 150
    await asyncio.sleep(0.3)
    assert await robot.p.ring_backend.get_frame() != first         # it turns
    assert (await robot.rig.cmd("ring.mode", mode="rainbow",
                                params={"period_ms": 1})).code == ErrorCode.INVALID_ARGS


async def test_rainbow_turns_once_per_period(robot) -> None:
    """After a full period the red pixel is back, half-way it's on the far side."""
    def _reddest() -> int:
        frame = robot.p.ring_backend.staged_frame()
        return max(range(len(frame)), key=lambda i: frame[i].r - frame[i].g - frame[i].b)

    await robot.rig.ok("ring.mode", mode="rainbow", params={"period_ms": 800})
    await asyncio.sleep(0.05)
    start, n = _reddest(), len(robot.p.ring_backend.staged_frame())
    await asyncio.sleep(0.4)
    half = (_reddest() - start) % n
    assert abs(half - n / 2) <= 3


async def test_the_loop_keeps_up_with_the_rainbow(robot) -> None:
    await robot.waiting_on(measure=True)
    robot.only("rainbow")
    robot.w.rainbow_s, robot.w.gap_s = 0.5, (0.5, 0.5)
    robot.fake.first_delay = 1.5
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.done(turn_id)
    [end] = [x["data"] for x in await robot.rig.log_lines() if x["event"] == "turn_end"]
    assert end["worst_lag_ms"] < 50


# ---- the timing log and the report ----


async def test_log_lines(robot) -> None:
    await robot.waiting_on(measure=True, participant="P07")
    robot.fake.first_delay = 0.7
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.done(turn_id)
    await robot.idle()
    raw = [x for x in await robot.rig.log_lines() if x["service"] == "routine"]
    assert {x["turn"] for x in raw} == {turn_id}
    assert {x["participant"] for x in raw} == {"P07"}
    assert {x["startup_count"] for x in raw} == {7}
    names = [x["event"] for x in raw]
    [started] = robot.rig.of("routine.started")
    assert raw[0]["event"] == "start"
    assert raw[0]["data"] == {"routine": "waiting", "run_id": started["run_id"]}
    assert names[-2:] == ["cue", "end"] and raw[-2]["data"] == {}
    ran = [x["data"] for x in raw if x["event"] == "action_end"]
    assert len(ran) >= 2 and all(d["how"] in ("done", "cut") for d in ran)
    assert raw[-1]["data"] == {"outcome": "done", "reason": "first_text", "actions": len(ran)}
    order = [x["event"] for x in await robot.rig.log_lines()]
    assert order.index("end") < order.index("turn_end")

    out = subprocess.run(
        [sys.executable, str(REPORT), "--csv", str(robot.rig.directory / "logs")],
        capture_output=True, text=True, check=True,
    ).stdout
    [row] = list(csv.DictReader(io.StringIO(out)))
    assert row["actions"] == str(len(ran))
    assert 0.6 < float(row["wait s"]) < 3.0
    assert row["waiting"] == "on"


async def test_a_wait_without_actions_shows_zero(robot) -> None:
    robot.w.first_s = (30.0, 30.0)
    await robot.waiting_on(measure=True)
    r = await robot.rig.send()
    await robot.rig.done(r["turn_id"])
    await robot.rig.log_lines()
    out = subprocess.run(
        [sys.executable, str(REPORT), "--csv", str(robot.rig.directory / "logs")],
        capture_output=True, text=True, check=True,
    ).stdout
    [row] = list(csv.DictReader(io.StringIO(out)))
    assert row["actions"] == "0" and float(row["wait s"]) >= 0


async def test_nothing_is_logged_when_not_measuring(robot) -> None:
    await robot.waiting_on()
    robot.fake.first_delay = 0.4
    turn_id = (await robot.rig.send())["turn_id"]
    await robot.rig.done(turn_id)
    assert robot.ended(turn_id)[0] == "done"             # it ran
    assert await robot.rig.log_lines() == []


def test_turn_timeout_is_shorter_than_the_routines() -> None:
    assert chat_service.TURN_TIMEOUT_S < waiting.MAX_S

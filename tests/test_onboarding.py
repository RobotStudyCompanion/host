"""The welcome (step 8), wired as ``__main__`` wires it, on the fake hardware.
``plans/step-8-onboarding.md`` section 4 lists what these cover.

The times are shortened. The real ones are checked by themselves
(:class:`TestConstants`).
"""
from __future__ import annotations

import asyncio
import json
import random
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import websockets

from rsc_host.auth import TokenAuth
from rsc_host.chat import WAIT_FOR_WELCOME
from rsc_host.config import VoiceSettings
from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.motion import Owner, current_owner
from rsc_host.peripherals.cyd import CydBridge
from rsc_host.peripherals.registry import setup
from rsc_host.protocol import Ack, ErrorCode
from rsc_host.routines import Onboarding, Waiting, onboarding
from rsc_host.routines.waiting import LOCKS
from rsc_host.server import Server
from rsc_host.state import StateStore
from rsc_host.voice import VoiceIO
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts
from tests.voice_rig import FRAME, room, speech

TOKEN = "welcome-test-token"
REPORT = Path(__file__).resolve().parent.parent / "scripts" / "timing_report.py"
MESSAGE = "The robot is welcoming a new user"
YELLOW = {"r": 255, "g": 200, "b": 0}
RED, GREEN = {"r": 150, "g": 0, "b": 0}, {"r": 0, "g": 150, "b": 0}

LINES = [
    "Hi, I am RSC, your Robot Study Companion.",
    "I can answer questions, explain topics and read text files you give me. "
    "I am a machine, which means I can be slow or wrong.",
    "I work without the internet. Our chats are saved automatically for next time.",
    "If you think I'm wrong, just tell me, and I'll try again.",
    "This is my light.",
    "And these are my flippers.",
    "Ask me anything. Type it, or press my button and speak.",
    "Now try to make me smile. Choose a happy face for my screen.",
    "You are all ready. Happy studying!",
]
BY_STEP = [LINES[0:1], LINES[1:6], LINES[6:7], LINES[7:8], LINES[8:9]]

SHORT: dict[str, Any] = {
    "first_question_s": 5.0, "smile_s": 5.0, "read_s": 0.01, "read_char_s": 0.0,
    "ring_colour_s": 0.04, "flippers_s": (0.03, 0.03), "wave_s": (0.02, 0.02),
}


class Robot:
    def __init__(self, rig: Rig, p: Any, w: Onboarding, fake: FakeOllama,
                 stt: FakeStt, tts: FakeTts) -> None:
        self.rig, self.p, self.w = rig, p, w
        self.fake, self.stt, self.tts = fake, stt, tts
        self.drives: list[tuple[str, float]] = []
        servo = p.servo_backend
        drive = servo.set_speed

        async def _noting(servo_id: str, speed: float) -> None:
            self.drives.append((servo_id, speed))
            await drive(servo_id, speed)

        servo.set_speed = _noting
        self._serial_before = len(p.serial_backend.written())

    # ---- doing ----

    async def start(self, owner: Owner | None = None) -> dict[str, Any]:
        return await self.as_(owner, "routine.run", routine="onboarding")

    async def as_(self, owner: Owner | None, verb: str, **args: Any) -> dict[str, Any]:
        ack = await self.cmd_as(owner, verb, **args)
        assert ack.ok, f"{verb}: {ack.code} {ack.message}"
        return ack.result or {}

    async def cmd_as(self, owner: Owner | None, verb: str, **args: Any) -> Ack:
        token = current_owner.set(owner)
        try:
            return await self.rig.cmd(verb, **args)
        finally:
            current_owner.reset(token)

    async def step(self, number: int, timeout: float = 10.0) -> None:
        await self.rig.until(lambda: number in self.steps(), timeout)

    async def asking(self) -> None:
        """Step 3, and the robot waits for the question."""
        await self.step(3)
        await self.rig.until(lambda: self.states()[-1:] == ["idle"], 10.0)

    async def ask(self, text: str = "What is photosynthesis?") -> str:
        return (await self.rig.send(text, conversation_id=self.w.chat_id))["turn_id"]

    async def smile(self) -> None:
        await self.rig.ok("cyd.mood", value="HAPPY")

    async def wanting_smile(self) -> None:
        await self.rig.until(lambda: LINES[7] in self.said(), 10.0)

    async def to(self, number: int) -> None:
        """Go on to a step."""
        if number >= 3:
            await self.asking()
        if number >= 4:
            await self.ask()
            await self.step(4)
        if number >= 5:
            await self.smile()
        await self.step(number)

    async def through(self) -> dict[str, Any]:
        """Start to finish, with a typed question and a smile."""
        await self.start()
        await self.to(5)
        return await self.over()

    async def over(self, timeout: float = 10.0) -> dict[str, Any]:
        await self.rig.until(lambda: self.rig.of("routine.done"), timeout)
        await self.rig.until(lambda: not self.w.running)
        await asyncio.sleep(0.02)
        return self.rig.of("routine.done")[-1]

    async def speak_to_it(self, *, press: bool, words: bool = True) -> str:
        """A spoken question, up to the end of the recording."""
        if press:
            await self.rig.chat.button_listen()
        else:
            await self.rig.ok("chat.listen", conversation_id=self.w.chat_id)
        await self.rig.until(lambda: self.p.audio.is_listening)
        turn_id = self.rig.services.robot.turn_id
        data = room(0.6) + (speech(0.6) + room(1.3) if words else room(0.5))
        for at in range(0, len(data), FRAME * 2):
            if not self.p.audio_backend.is_capturing():
                break
            self.p.audio_backend.emit_capture(data[at:at + FRAME * 2])
            await asyncio.sleep(0)
        return turn_id

    # ---- seeing ----

    @property
    def state(self) -> str:
        return self.rig.services.robot.state

    @property
    def onboarded(self) -> bool:
        saved = StateStore(self.rig.directory).read("settings")
        assert saved.get("onboarding", True) is self.rig.services.settings.onboarding
        return not self.rig.services.settings.onboarding

    def steps(self) -> list[int]:
        return [d["step"] for d in self.rig.of("routine.step")]

    def said(self) -> list[str]:
        return [d["text"] for d in self.rig.of("chat.said")]

    def spoken(self) -> list[str]:
        return [r["text"] for r in self.tts.requests]

    def states(self) -> list[str]:
        return [d["state"] for d in self.rig.of("robot.state")]

    def serial(self) -> list[str]:
        return list(self.p.serial_backend.written())[self._serial_before:]

    def rings(self) -> list[tuple[str, dict[str, Any]]]:
        return [(d["mode"], d["params"]) for d in self.rig.of("ring.mode")]

    def at_rest(self) -> bool:
        return not (self.p.flipper_left.moving or self.p.flipper_right.moving)

    async def lines(self) -> list[tuple[str, dict[str, Any]]]:
        return [(x["event"], x["data"]) for x in await self.rig.log_lines()
                if x["service"] == "routine"]

    async def messages(self) -> list[dict[str, Any]]:
        chat = await self.rig.ok("chat.get", id=self.w.chat_id)
        return chat["messages"]

    async def nothing_left(self) -> None:
        """Everything is as before, and stays so."""
        sent, shown = len(self.drives), len(self.serial())
        assert self.at_rest() and not self.p.audio.is_playing
        assert self.state == "idle" and self.states()[-1] == "idle"
        assert self.serial()[-1:] in (["show:off"], [])
        assert (await self.rig.ok("routine.status")) == {"routine": None}
        assert (await self.rig.cmd("cyd.mood_cycle", value="on")).ok
        await asyncio.sleep(0.3)
        assert self.drives[sent:] == [] and len(self.serial()) == shown + 1


@pytest.fixture(autouse=True)
def quick_probe(monkeypatch) -> None:
    async def _no_answer(self: CydBridge, **_: Any) -> bool:
        return self._probe_failed("test")

    monkeypatch.setattr(CydBridge, "probe_push_support", _no_answer)


@asynccontextmanager
async def running(tmp_path: Path, **times: Any) -> AsyncIterator[Robot]:
    with FakeOllama() as fake, FakeStt() as stt, FakeTts() as tts:
        tts.seconds = 0.05
        dispatcher, bus, store = Dispatcher(), EventBus(), StateStore(tmp_path)
        p = await setup(dispatcher, bus, backend="fake", state=store)
        w = Onboarding.of(p, **{**SHORT, **times})
        rig = await Rig(
            tmp_path, fake, state=store, dispatcher=dispatcher, bus=bus,
            voice_settings=VoiceSettings(stt_uri=stt.uri, tts_uri=tts.uri),
            voice_io=VoiceIO.of(p), waiting=Waiting.of(p, rng=random.Random(7)), onboarding=w,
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


# ---- the words and the numbers ----


class TestConstants:
    def test_lines(self) -> None:
        o = onboarding
        assert [o.GREETING, *o.INTRO, o.LIGHT, o.FLIPPERS, o.FIRST_QUESTION, o.SMILE,
                o.FINISH] == LINES
        assert o.CHAT_TITLE == "Welcome"

    def test_numbers(self) -> None:
        o = onboarding
        assert (o.FIRST_QUESTION_S, o.SMILE_S, o.MAX_S) == (180.0, 120.0, 900.0)
        assert (o.READ_S, o.READ_CHAR_S, o.TTS_CHECK_S) == (1.0, 0.06, 0.5)
        assert (RED, GREEN) == o.RING_COLOURS and o.RING_COLOUR_S == 1.5
        assert (o.GREETING_FACE, o.SAD_FACE, o.SMILE_FACE) == ("HAPPY", "SAD", "HAPPY")
        assert o.FLIPPERS_OUT == {"left": 1.0, "right": -1.0}
        assert o.FLIPPERS_BACK == {"left": -1.0, "right": 1.0}
        assert (o.FLIPPERS_OUT_S, o.FLIPPERS_BACK_S) == (0.4, 0.4)
        assert (o.WAVE_OUT, o.WAVE_BACK) == ({"right": 1.0}, {"right": -1.0})
        assert (o.WAVE_OUT_S, o.WAVE_BACK_S, o.WAVE_TIMES) == (0.5, 0.5, 2)


# ---- the whole welcome ----


class TestWhole:
    async def test_start_to_finish(self, robot) -> None:
        await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
        done = await robot.through()
        assert done["outcome"] == "done" and "reason" not in done and done["turn_id"] is None
        assert robot.onboarded
        assert robot.steps() == [1, 2, 3, 4, 5]
        assert robot.said() == LINES and robot.spoken() == LINES
        messages = await robot.messages()
        mine = [m for m in messages if m["source"] == "routine"]
        assert [m["text"] for m in mine] == LINES
        assert {(m["role"], m["status"]) for m in mine} == {("assistant", "done")}
        assert [m["turn_id"] for m in mine] == [d["turn_id"] for d in robot.rig.of("chat.said")]
        assert len({m["turn_id"] for m in mine}) == len(LINES)
        # The question and its answer come between steps 3 and 4.
        sources = ["routine"] * 7 + ["console"] * 2 + ["routine"] * 2
        assert [m["source"] for m in messages] == sources
        assert robot.serial() == ["show:HAPPY", "show:off", "show:SAD", "mood:HAPPY"]
        assert robot.rings()[1:] == [
            ("solid", RED), ("solid", GREEN), ("solid", YELLOW)]
        wave = [("right", 1.0), ("right", -1.0)] * 2 + [("right", 0.0)]
        both = [("left", 1.0), ("right", -1.0), ("left", -1.0), ("right", 1.0)]
        assert robot.drives[:5] == wave and robot.drives[-5:] == wave
        assert robot.drives[5:9] == both
        assert set(robot.drives[9:11]) == {("left", 0.0), ("right", 0.0)}
        assert len(robot.drives) == 16
        chat = await robot.rig.ok("chat.status")
        assert chat["active_id"] == robot.w.chat_id and chat["state"] == "idle"

    async def test_each_line_is_in_its_step(self, robot) -> None:
        await robot.through()
        seen: list[list[str]] = []
        for e in robot.rig.events:
            if e.topic == "routine.step":
                seen.append([])
            elif e.topic == "chat.said":
                seen[-1].append(e.data["text"])
        assert seen == BY_STEP

    async def test_events(self, robot) -> None:
        result = await robot.start()
        assert set(result) == {"run_id", "conversation_id"}
        assert result["conversation_id"] == robot.w.chat_id
        await robot.to(5)
        await robot.over()
        [started] = robot.rig.of("routine.started")
        assert started == {"run_id": result["run_id"], "routine": "onboarding",
                           "turn_id": None, "locks": sorted(LOCKS)}
        free = LOCKS - {"cyd.mood", "cyd.mood_cycle"}
        assert robot.rig.of("routine.step") == [
            {"run_id": result["run_id"], "routine": "onboarding", "step": n, "of": 5,
             "locks": sorted(free if n == 4 else LOCKS)} for n in (1, 2, 3, 4, 5)]
        assert all(set(d) == {"conversation_id", "turn_id", "text"}
                   for d in robot.rig.of("chat.said"))
        assert robot.rig.of("chat.active")[0] == {"conversation_id": robot.w.chat_id}
        assert robot.rig.of("robot_speech.started") == []     # the lines have no turn
        welcome = [d for d in robot.rig.of("robot.state") if d["state"] == "welcome"]
        assert welcome and all(d == {"state": "welcome"} for d in welcome)
        assert robot.states() == ["welcome", "idle", "thinking", "idle", "welcome", "idle"]
        topics = [e.topic for e in robot.rig.events]
        last = len(topics) - 1 - topics[::-1].index("robot.state")
        assert topics.index("settings.changed") < topics.index("routine.done") < last

    async def test_status(self, robot) -> None:
        assert await robot.rig.ok("routine.status") == {"routine": None}
        result = await robot.start()
        await robot.asking()
        assert await robot.rig.ok("routine.status") == {"routine": {
            "run_id": result["run_id"], "routine": "onboarding", "turn_id": None,
            "locks": sorted(LOCKS), "step": 3, "of": 5,
            "conversation_id": result["conversation_id"]}}
        await robot.ask()
        await robot.step(4)
        status = (await robot.rig.ok("routine.status"))["routine"]
        assert status["step"] == 4 and "cyd.mood" not in status["locks"]

    async def test_happy_goes_away_after_step_1(self, robot) -> None:
        await robot.start()
        await robot.step(2)
        assert robot.serial() == ["show:HAPPY", "show:off"]

    async def test_a_new_chat_each_time(self, robot) -> None:
        first = await robot.start()
        await robot.rig.ok("robot.stop_all")
        second = await robot.start()
        assert first["conversation_id"] != second["conversation_id"]
        chats = (await robot.rig.ok("chat.list"))["chats"]
        assert [c["title"] for c in chats] == ["Welcome", "Welcome"]

    async def test_lights_and_flippers_start_with_the_sound(self, robot) -> None:
        robot.tts.mode, robot.tts.delay, robot.tts.seconds = "slow", 0.25, 1.0
        await robot.start()
        await robot.rig.until(lambda: robot.said()[-1:] == [LINES[0]])
        await asyncio.sleep(0.1)
        assert robot.drives == []             # the text is there, the sound isn't
        await robot.rig.until(lambda: robot.drives)
        assert robot.p.audio.is_playing
        await robot.rig.ok("robot.stop_all")

    async def test_the_answer_is_spoken_too(self, robot) -> None:
        await robot.rig.ok("settings.set", speak_typed=True)
        await robot.start()
        await robot.asking()
        turn_id = await robot.ask()
        await robot.step(4)
        assert robot.rig.of("robot_speech.done", turn_id)[0]["outcome"] == "done"

    @pytest.mark.parametrize("press", [True, False])
    async def test_a_spoken_question(self, robot, press) -> None:
        await robot.start()
        await robot.asking()
        turn_id = await robot.speak_to_it(press=press)
        await robot.step(4, 15.0)
        [turn] = robot.rig.of("chat.turn", turn_id)
        assert turn["conversation_id"] == robot.w.chat_id and turn["new_chat"] is False
        assert robot.rig.of("chat.done", turn_id)[0]["outcome"] == "done"

    async def test_nothing_heard_keeps_waiting(self, robot) -> None:
        await robot.start()
        await robot.asking()
        turn_id = await robot.speak_to_it(press=True, words=False)
        await robot.rig.ok("chat.listen.stop")
        await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id), 8.0)
        await robot.rig.until(lambda: robot.state == "idle")
        assert robot.steps()[-1] == 3
        await robot.ask()
        await robot.step(4)

    async def test_the_model_never_reads_the_lines(self, robot) -> None:
        await robot.through()
        sent = await robot.rig.send("And again?", conversation_id=robot.w.chat_id)
        await robot.rig.done(sent["turn_id"])
        for request in robot.fake.chat_requests():
            text = json.dumps(request)
            assert not [line for line in LINES if json.dumps(line)[1:-1] in text]
        assert "What is photosynthesis?" in json.dumps(robot.fake.chat_requests()[-1])

    @pytest.mark.parametrize("waiting", [True, False])
    async def test_waiting_changes_nothing(self, robot, waiting) -> None:
        await robot.rig.ok("research.set", waiting=waiting)
        robot.fake.first_delay = 0.5
        await robot.through()
        assert [d["routine"] for d in robot.rig.of("routine.started")] == ["onboarding"]
        assert robot.serial() == ["show:HAPPY", "show:off", "show:SAD", "mood:HAPPY"]
        assert [m for m, _ in robot.rings()] == ["solid", "solid", "off"]
        assert len(robot.drives) == 16

    async def test_the_button_goes_on_in_welcome(self, robot) -> None:
        """S8-06: also when no question was asked, so there was no turn."""
        robot.w.first_question_s = 0.05
        await robot.start()
        await robot.wanting_smile()
        await robot.smile()
        await robot.over()
        assert robot.rig.chat.target_for_unnamed_question() == robot.w.chat_id

    async def test_the_other_routine_afterwards(self, robot) -> None:
        await robot.through()
        await robot.rig.ok("research.set", waiting=True)
        robot.fake.mode = "stall"
        await robot.rig.send()
        await robot.rig.until(lambda: len(robot.rig.of("routine.started")) == 2)
        assert robot.rig.of("routine.started")[-1]["routine"] == "waiting"
        await robot.rig.ok("chat.stop")


# ---- speech ----


class TestSpeech:
    async def test_muted(self, robot) -> None:
        await robot.rig.ok("audio.mute", muted=True)
        done = await robot.through()
        assert done["outcome"] == "done"
        assert robot.said() == LINES and robot.spoken() == []
        assert len(robot.drives) == 16 and ("solid", GREEN) in robot.rings()

    async def test_reading_time(self, robot) -> None:
        robot.w.read_s, robot.w.read_char_s = 0.2, 0.01
        await robot.rig.ok("audio.mute", muted=True)
        began = time.perf_counter()
        await robot.start()
        await robot.step(2)
        took = time.perf_counter() - began
        assert 0.2 + 0.01 * len(LINES[0]) <= took < 1.2

    @pytest.mark.parametrize("mode", ["down", "fail", "cut"])
    async def test_speech_service_down(self, robot, mode) -> None:
        robot.tts.mode = mode
        done = await robot.through()
        assert done["outcome"] == "done" and robot.said() == LINES
        assert len(robot.drives) == 16

    async def test_speech_comes_back(self, robot) -> None:
        """Asked again before each line (Kevin, 3 Dec)."""
        robot.tts.mode = "fail"
        await robot.start()
        await robot.rig.until(lambda: LINES[1] in robot.said())
        robot.tts.mode = "normal"
        await robot.asking()
        assert robot.spoken()[-1] == LINES[6] and robot.rig.chat.voice.tts.ready

    async def test_no_hardware_for_speech(self, robot) -> None:
        robot.rig.chat.voice.io = None
        done = await robot.through()
        assert done["outcome"] == "done" and robot.said() == LINES

    async def test_stop_play_silences_one_line(self, robot) -> None:
        robot.tts.seconds = 5.0
        await robot.start()
        await robot.rig.until(lambda: robot.p.audio.is_playing)
        began = time.perf_counter()
        robot.tts.seconds = 0.05
        await robot.rig.ok("audio.stop_play")
        assert time.perf_counter() - began < 0.5
        await robot.step(2)
        assert time.perf_counter() - began < 1.0
        assert robot.said()[0] == LINES[0]
        await robot.asking()
        assert robot.said() == LINES[:7] and robot.spoken()[1:] == LINES[1:7]
        assert robot.rig.of("routine.done") == []

    async def test_stop_play_during_the_answer_stops_the_answer(self, robot) -> None:
        await robot.rig.ok("settings.set", speak_typed=True)
        await robot.start()
        await robot.asking()
        robot.tts.seconds = 5.0
        turn_id = await robot.ask()
        await robot.rig.until(lambda: robot.state == "speaking")
        robot.tts.seconds = 0.05
        await robot.rig.ok("audio.stop_play")
        await robot.step(4)
        assert robot.rig.of("robot_speech.done", turn_id)[0]["outcome"] == "stopped"

    async def test_the_microphone_stays_closed(self, robot) -> None:
        await robot.p.audio.start_capture()
        robot.tts.seconds = 1.0
        await robot.start()
        assert not robot.p.audio.is_capturing
        for verb, args in (("audio.selftest", {"seconds": 0.5}),
                           ("audio.play_url", {"url": "http://127.0.0.1:9/x.wav"})):
            ack = await robot.rig.cmd(verb, **args)
            assert not ack.ok
        with pytest.raises(Exception, match=MESSAGE):
            await robot.p.audio.start_capture()
        with pytest.raises(Exception, match=MESSAGE):
            await robot.p.audio.play(b"")
        ack = await robot.rig.cmd("audio.selftest", seconds=0.5)
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        await robot.rig.ok("audio.capture.stop")
        assert robot.rig.of("routine.done") == []


# ---- questions, and who may ask ----


class TestQuestions:
    @pytest.mark.parametrize("number", [1, 2, 4, 5])
    async def test_refused_outside_step_3(self, robot, number) -> None:
        robot.tts.seconds = 0.3
        result = await robot.start()
        await robot.to(number)
        asked = len(robot.rig.of("chat.turn"))
        for chat_id in (result["conversation_id"], None):
            for verb, args in (("chat.send", {"text": "Why?"}), ("chat.listen", {})):
                ack = await robot.rig.cmd(verb, conversation_id=chat_id, **args)
                assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        assert robot.state == "welcome" and len(robot.rig.of("chat.turn")) == asked

    async def test_only_the_welcome_chat_in_step_3(self, robot) -> None:
        other = await robot.rig.send("Before the welcome")
        await robot.rig.done(other["turn_id"])
        await robot.rig.until(lambda: robot.state == "idle")
        await robot.start()
        await robot.asking()
        for chat_id in (other["conversation_id"], None, "no such chat"):
            for verb, args in (("chat.send", {"text": "Why?"}), ("chat.listen", {})):
                ack = await robot.rig.cmd(verb, conversation_id=chat_id, **args)
                assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        assert robot.state == "idle" and robot.steps()[-1] == 3
        await robot.ask()
        await robot.step(4)

    async def test_one_question_at_a_time(self, robot) -> None:
        await robot.start()
        await robot.asking()
        robot.fake.mode = "stall"
        turn_id = await robot.ask()
        ack = await robot.rig.cmd("chat.send", text="Too?", conversation_id=robot.w.chat_id)
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, "The robot is answering")
        ack = await robot.rig.cmd("chat.send", text="New chat?")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        await robot.rig.ok("chat.stop")
        await robot.step(4)
        assert [d["turn_id"] for d in robot.rig.of("chat.turn")] == [turn_id]

    async def test_no_second_question_between_answer_and_step_4(self, robot, monkeypatch) -> None:
        publish, acks = robot.rig.bus.publish, []

        async def _then_ask(event: Any) -> None:
            await publish(event)
            if event.topic == "chat.done":
                acks.append(await robot.rig.cmd(
                    "chat.send", text="One more", conversation_id=robot.w.chat_id))

        await robot.start()
        await robot.asking()
        monkeypatch.setattr(robot.rig.bus, "publish", _then_ask)
        await robot.ask()
        await robot.step(4)
        assert [a.message for a in acks] == [MESSAGE]

    async def test_a_refused_question_keeps_it_open(self, robot) -> None:
        await robot.start()
        await robot.asking()
        ack = await robot.rig.cmd("chat.send", text="With a file", file_ids=["nope"],
                                  conversation_id=robot.w.chat_id)
        assert ack.code == ErrorCode.BAD_FILE
        assert robot.state == "idle" and robot.steps()[-1] == 3
        await robot.ask()
        await robot.step(4)

    @pytest.mark.parametrize("mode", ["404", "down", "cut"])
    async def test_model_down(self, robot, mode) -> None:
        robot.fake.mode, robot.fake.cut_after_chunks = mode, 0
        await robot.start()
        await robot.asking()
        turn_id = await robot.ask()
        await robot.step(4)
        assert robot.rig.of("chat.done", turn_id)[0]["outcome"] == "failed"

    async def test_answer_stopped(self, robot) -> None:
        await robot.start()
        await robot.asking()
        robot.fake.mode = "stall"
        await robot.ask()
        await robot.rig.ok("chat.stop")
        await robot.step(4)

    async def test_chat_stop_does_not_end_the_welcome(self, robot) -> None:
        robot.tts.seconds = 0.5
        await robot.start()
        assert await robot.rig.ok("chat.stop") == {"stopped": False}
        await robot.step(2)

    async def test_no_question_in_time(self, robot) -> None:
        robot.w.first_question_s = 0.1
        await robot.start()
        await robot.step(4)
        assert robot.rig.of("chat.turn") == []

    async def test_still_speaking_when_the_time_is_up(self, robot) -> None:
        robot.w.first_question_s = 0.3
        await robot.start()
        await robot.asking()
        await robot.rig.chat.button_listen()
        await robot.rig.until(lambda: robot.p.audio.is_listening)
        await asyncio.sleep(0.6)
        assert robot.steps()[-1] == 3 and robot.state == "listening"
        data = speech(0.6) + room(0.6) + speech(0.6) + room(1.3)
        for at in range(0, len(data), FRAME * 2):
            if not robot.p.audio_backend.is_capturing():
                break
            robot.p.audio_backend.emit_capture(data[at:at + FRAME * 2])
            await asyncio.sleep(0)
        await robot.step(4, 15.0)
        assert len(robot.rig.of("chat.done")) == 1     # it waited for the answer

    async def test_the_robot_is_free_while_it_waits(self, robot) -> None:
        await robot.start()
        await robot.asking()
        status = await robot.rig.ok("chat.status")
        assert (status["state"], status["turn_id"]) == ("idle", None)


# ---- the smile ----


class TestSmile:
    async def test_cycling_is_not_a_smile(self, robot) -> None:
        """Faces the screen shows by itself never count (Kevin, 3 Dec)."""
        robot.w.smile_s = 0.6
        await robot.start()
        await robot.to(4)
        await robot.wanting_smile()
        for face in ("SAD", "HAPPY", "EXCITED", "HAPPY"):
            await robot.p.serial_backend.inject(f"host_face:{face}")
        await robot.rig.until(lambda: robot.p.cyd.snapshot()["mood"] == "HAPPY")
        await asyncio.sleep(0.2)
        assert robot.steps()[-1] == 4
        await robot.step(5)
        assert robot.serial()[-1] == "show:off"

    @pytest.mark.parametrize("face", ["EXCITED", "NEUTRAL", "SAD"])
    async def test_only_happy(self, robot, face) -> None:
        await robot.start()
        await robot.to(4)
        await robot.rig.ok("cyd.mood", value=face)
        await asyncio.sleep(0.4)
        assert robot.steps()[-1] == 4
        await robot.smile()
        await robot.step(5)

    async def test_happy_when_it_already_was(self, robot) -> None:
        """Nothing changes in cyd.state, so the command itself must count."""
        await robot.smile()
        await robot.start()
        await robot.to(4)
        await robot.smile()
        await robot.step(5)

    async def test_the_chosen_face_stays(self, robot) -> None:
        await robot.through()
        assert robot.serial()[-1] == "mood:HAPPY"
        assert robot.p.cyd.snapshot()["mood"] == "HAPPY"

    async def test_a_smile_during_the_line(self, robot) -> None:
        robot.tts.seconds = 0.6
        await robot.start()
        await robot.to(4)
        await robot.smile()
        assert robot.steps()[-1] == 4        # the line is finished first
        await robot.step(5)

    async def test_no_smile_in_time(self, robot) -> None:
        robot.w.smile_s = 0.1
        await robot.start()
        await robot.to(4)
        done = await robot.over()
        assert done["outcome"] == "done" and robot.onboarded
        assert robot.serial() == ["show:HAPPY", "show:off", "show:SAD", "show:off"]


# ---- the lock ----


async def test_the_lock(robot) -> None:
    from tests.test_waiting import ALLOWED, REFUSED

    robot.tts.seconds = 0.3
    await robot.start()
    for number in (1, 3, 4):
        await robot.to(number)
        for verb, args in REFUSED.items():
            if number == 4 and verb in ("cyd.mood", "cyd.mood_cycle"):
                continue
            ack = await robot.rig.cmd(verb, **args)
            assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE), verb
        if number == 1:
            for verb, args in ALLOWED.items():
                if verb != "audio.stop_play":
                    assert (await robot.rig.cmd(verb, **args)).ok, verb
    assert (await robot.rig.cmd("cyd.mood_cycle", value="off")).ok
    assert (await robot.rig.cmd("cyd.mood", value="HAPPY")).ok
    await robot.step(5)
    ack = await robot.rig.cmd("cyd.mood", value="SAD")
    assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
    await robot.over()
    assert (await robot.rig.cmd("cyd.mood", value="SAD")).ok


# ---- every way it ends ----


class TestEnds:
    @pytest.mark.parametrize("number", [1, 2, 3, 4, 5])
    async def test_skip(self, robot, number) -> None:
        robot.tts.seconds = 0.3
        await robot.rig.ok("research.set", measure=True)
        await robot.start()
        await robot.to(number)
        assert await robot.rig.ok("routine.skip") == {"skipped": True}
        done = await robot.over()
        assert done["outcome"] == "skipped" and "reason" not in done and robot.onboarded
        lines = await robot.lines()
        assert lines[-2:] == [("skipped", {"step": number}),
                              ("end", {"outcome": "skipped", "reason": None})]
        if number == 5:
            assert robot.serial()[-1] == "mood:HAPPY"
        else:
            await robot.nothing_left()
        assert (await robot.rig.ok("chat.status"))["active_id"] == robot.w.chat_id

    @pytest.mark.parametrize("number", [1, 2, 3, 4, 5])
    async def test_stop_all(self, robot, number) -> None:
        robot.tts.seconds = 0.3
        await robot.rig.ok("research.set", measure=True)
        await robot.start()
        await robot.to(number)
        assert await robot.rig.ok("robot.stop_all") == {"stopped": ["routine"]}
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("cancelled", "stopped_by_user")
        assert not robot.onboarded
        assert (await robot.lines())[-2:] == [
            ("cancelled", {"step": number, "why": "stopped_by_user"}),
            ("end", {"outcome": "cancelled", "reason": "stopped_by_user"})]
        sent = len(robot.drives)
        await asyncio.sleep(0.4)
        assert robot.drives[sent:] == [] and robot.at_rest()
        assert robot.state == "idle" and not robot.p.audio.is_playing

    @pytest.mark.parametrize("what", ["wave", "both"])
    async def test_stop_all_while_a_flipper_moves(self, tmp_path, what) -> None:
        async with running(tmp_path, wave_s=(5.0, 5.0) if what == "wave" else (0.02, 0.02),
                           flippers_s=(5.0, 5.0)) as robot:
            await robot.start()
            flipper = robot.p.flipper_left if what == "both" else robot.p.flipper_right
            await robot.rig.until(lambda: flipper.moving, 10.0)
            assert "routine" in (await robot.rig.ok("robot.stop_all"))["stopped"]
            assert robot.at_rest()
            sent = len(robot.drives)
            await asyncio.sleep(0.4)
            assert robot.drives[sent:] == []

    async def test_the_ring_comes_back(self, tmp_path) -> None:
        async with running(tmp_path, ring_colour_s=5.0) as robot:
            await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
            await robot.start()
            await robot.rig.until(lambda: robot.p.ring.current_params == RED, 10.0)
            await robot.rig.ok("routine.skip")
            assert (robot.p.ring.current_mode, robot.p.ring.current_params) == ("solid", YELLOW)

    async def test_speech_stops_with_it(self, robot) -> None:
        robot.tts.seconds = 5.0
        await robot.start()
        await robot.rig.until(lambda: robot.p.audio.is_playing)
        began = time.perf_counter()
        await robot.rig.ok("routine.skip")
        assert not robot.p.audio.is_playing and time.perf_counter() - began < 0.5
        await robot.nothing_left()

    async def test_held_press(self, robot) -> None:
        robot.tts.seconds = 5.0
        await robot.start()
        await robot.rig.until(lambda: robot.p.audio.is_playing)
        state = robot.rig.services.robot
        state.on_press({"pin": 23})
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("cancelled", "stopped_by_user")
        state.on_release()
        assert not robot.onboarded
        await robot.nothing_left()

    async def test_short_press_blinks(self, robot, monkeypatch) -> None:
        blinks: list[int] = []

        async def _blink() -> None:
            blinks.append(1)

        state = robot.rig.services.robot
        monkeypatch.setattr(state, "blink", _blink)
        robot.tts.seconds = 0.5
        await robot.start()
        state.on_press({"pin": 23})
        state.on_release()
        await asyncio.sleep(0.05)
        assert blinks == [1] and robot.rig.of("routine.done") == []
        await robot.step(2)

    async def test_held_press_while_listening_cancels_the_question(self, robot) -> None:
        await robot.start()
        await robot.asking()
        await robot.rig.chat.button_listen()
        await robot.rig.until(lambda: robot.p.audio.is_listening)
        state = robot.rig.services.robot
        turn_id = state.turn_id
        state.on_press({"pin": 23})
        await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id))
        assert robot.rig.of("chat.listen.done", turn_id)[0]["outcome"] == "cancelled"
        assert robot.rig.of("routine.done") == []
        await robot.rig.until(lambda: robot.state == "idle")
        await robot.ask()
        await robot.step(4)

    async def test_held_press_during_the_answer(self, robot) -> None:
        await robot.start()
        await robot.asking()
        robot.fake.mode = "stall"
        turn_id = await robot.ask()
        robot.rig.services.robot.on_press({"pin": 23})
        await robot.step(4)
        assert robot.rig.of("chat.done", turn_id)[0]["outcome"] == "stopped"
        assert robot.rig.of("routine.done") == []

    @pytest.mark.parametrize("number", [1, 3, 4])
    @pytest.mark.parametrize("verb", ["chat.delete", "chat.delete_all"])
    async def test_welcome_chat_deleted(self, robot, number, verb) -> None:
        robot.tts.seconds = 0.3
        await robot.start()
        await robot.to(number)
        args = {"id": robot.w.chat_id} if verb == "chat.delete" else {"confirm": True}
        await robot.rig.ok(verb, **args)
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("cancelled", "deleted")
        assert not robot.onboarded
        assert (await robot.rig.ok("chat.list")) == {"chats": [], "active_id": None}
        await robot.nothing_left()

    async def test_deleted_during_the_answer(self, robot) -> None:
        await robot.start()
        await robot.asking()
        robot.fake.mode = "stall"
        turn_id = await robot.ask()
        await robot.rig.ok("chat.delete", id=robot.w.chat_id)
        assert robot.rig.of("chat.done", turn_id)[0]["reason"] == "deleted"
        assert (await robot.over())["reason"] == "deleted"
        assert robot.state == "idle"

    async def test_another_chat_deleted_changes_nothing(self, robot) -> None:
        other = await robot.rig.send("Before")
        await robot.rig.done(other["turn_id"])
        await robot.rig.until(lambda: robot.state == "idle")
        await robot.start()
        await robot.rig.ok("chat.delete", id=other["conversation_id"])
        await robot.step(2)
        assert robot.rig.of("routine.done") == []

    @pytest.mark.parametrize("verb", ["chat.delete", "chat.delete_all"])
    async def test_deleted_afterwards_changes_nothing(self, robot, verb) -> None:
        await robot.through()
        args = {"id": robot.w.chat_id} if verb == "chat.delete" else {"confirm": True}
        await robot.rig.ok(verb, **args)
        assert robot.onboarded and len(robot.rig.of("routine.done")) == 1

    @pytest.mark.parametrize("number", [1, 2, 3, 4, 5])
    async def test_host_stopping_offers_it_again(self, robot, number) -> None:
        robot.tts.seconds = 0.3
        await robot.start()
        await robot.to(number)
        await robot.rig.services.stop()
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("cancelled", "restart")
        assert not robot.onboarded and robot.at_rest()

    async def test_power_off(self, robot) -> None:
        robot.tts.seconds = 5.0
        await robot.rig.ok("ring.mode", mode="solid", params=YELLOW)
        await robot.start()
        await robot.rig.until(lambda: robot.p.audio.is_playing)
        assert (await robot.rig.ok("system.poweroff", confirm=True, delay_s=30.0))["scheduled"]
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("cancelled", "restart")
        assert robot.p.ring.current_mode == "off" and not robot.onboarded
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert (ack.code, ack.message) == (
            ErrorCode.PERIPHERAL_BUSY, "The robot is shutting down")
        assert robot.state == "idle"

    async def test_killed_mid_welcome_offers_it_again(self, robot, tmp_path) -> None:
        """No cleanup at all: what is on disk says not onboarded."""
        await robot.start()
        await robot.asking()
        assert StateStore(tmp_path).read("settings").get("onboarding", True) is True

    async def test_broken(self, robot, monkeypatch) -> None:
        async def _bug(*_a: Any) -> None:
            raise RuntimeError("a bug")

        monkeypatch.setattr(robot.w, "_colours", _bug)
        await robot.rig.ok("research.set", measure=True)
        await robot.start()
        done = await robot.over()
        assert (done["outcome"], done["reason"]) == ("failed", "error")
        assert not robot.onboarded
        assert (await robot.lines())[-1] == ("end", {"outcome": "failed", "reason": "error"})
        await robot.nothing_left()

    @pytest.mark.parametrize("max_s", [0.2, 1.5])
    async def test_time_is_up(self, tmp_path, max_s) -> None:
        async with running(tmp_path, max_s=max_s) as robot:
            await robot.start()
            done = await robot.over()
            assert (done["outcome"], done["reason"]) == ("failed", "timeout")
            assert not robot.onboarded
            await robot.nothing_left()

    async def test_started_again_after_a_cancel(self, robot) -> None:
        await robot.start()
        await robot.rig.ok("robot.stop_all")
        robot.rig.events.clear()
        done = await robot.through()
        assert done["outcome"] == "done" and robot.onboarded
        assert robot.said() == LINES

    async def test_everything_is_tried(self, robot, monkeypatch) -> None:
        """One cleanup step that fails doesn't keep the robot."""
        async def _broken(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("broken")

        robot.tts.seconds = 0.3
        await robot.start()
        monkeypatch.setattr(robot.w, "restore", _broken)
        monkeypatch.setattr(robot.rig.services.settings, "change", _broken)
        await robot.rig.ok("routine.skip")
        assert robot.state == "idle" and not robot.w.running


# ---- the step 3 answer stops with it (S8-29) ----


class TestAnswerStops:
    @pytest.mark.parametrize("how", ["skip", "stop_all", "closed"])
    async def test_while_answering(self, robot, how) -> None:
        owner = Owner("tab-a")
        await robot.start(owner)
        await robot.asking()
        robot.fake.mode = "stall"
        turn_id = await robot.ask()
        await self._end(robot, owner, how)
        await robot.rig.until(lambda: robot.rig.of("chat.done", turn_id))
        done = robot.rig.of("chat.done", turn_id)[0]
        assert (done["outcome"], done["reason"]) == ("stopped", "stopped_by_user")
        await robot.rig.until(lambda: robot.state == "idle")
        assert (await robot.over())["outcome"] == ("skipped" if how == "skip" else "cancelled")

    @pytest.mark.parametrize("how", ["skip", "stop_all", "closed"])
    async def test_while_listening(self, robot, how) -> None:
        owner = Owner("tab-a")
        await robot.start(owner)
        await robot.asking()
        await robot.rig.chat.button_listen()
        await robot.rig.until(lambda: robot.p.audio.is_listening)
        turn_id = robot.rig.services.robot.turn_id
        await self._end(robot, owner, how)
        await robot.rig.until(lambda: robot.rig.of("chat.listen.done", turn_id))
        assert robot.rig.of("chat.listen.done", turn_id)[0]["outcome"] == "cancelled"
        await robot.rig.until(lambda: robot.state == "idle")

    @staticmethod
    async def _end(robot: Robot, owner: Owner, how: str) -> None:
        if how == "skip":
            await robot.as_(owner, "routine.skip")
        elif how == "stop_all":
            stopped = (await robot.rig.ok("robot.stop_all"))["stopped"]
            assert stopped[:2] == ["routine", "chat"]
        else:
            await robot.rig.services.connection_closed(owner)


# ---- who may do what ----


class TestConsoles:
    async def test_a_second_consoles_skip_is_refused(self, robot) -> None:
        a, b = Owner("tab-a"), Owner("tab-b")
        await robot.start(a)
        ack = await robot.cmd_as(b, "routine.skip")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        assert robot.rig.of("routine.done") == [] and not robot.onboarded
        await robot.as_(a, "routine.skip")
        assert robot.onboarded

    async def test_skip_in_the_window(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True)
        assert await robot.rig.ok("routine.skip") == {"skipped": True}
        assert robot.onboarded and robot.rig.of("routine.done") == []
        assert await robot.lines() == [("skipped", {"step": 0})]
        assert await robot.rig.ok("routine.skip") == {"skipped": True}
        assert await robot.lines() == [("skipped", {"step": 0})]

    async def test_the_flippers_belong_to_nobody(self, tmp_path) -> None:
        async with running(tmp_path, wave_s=(5.0, 5.0)) as robot:
            owner = Owner("tab-a")
            await robot.start(owner)
            await robot.rig.until(lambda: robot.p.flipper_right.moving)
            assert robot.p.motion.owned() == {}

    @pytest.mark.parametrize("number", [1, 2, 3, 4, 5])
    async def test_the_starting_console_closes(self, robot, number) -> None:
        robot.tts.seconds = 0.3
        async with served(robot) as connect:
            starter, other = await connect(), await connect()
            assert (await _call(starter, "routine.run", routine="onboarding"))["ok"]
            robot.tts.seconds = 2.0 if number == 5 else 0.3
            readers = [asyncio.create_task(_read(ws)) for ws in (starter, other)]
            await robot.to(number)
            await other.close()
            await asyncio.sleep(0.1)
            assert robot.rig.of("routine.done") == []
            await starter.close()
            await asyncio.gather(*readers)
            done = await robot.over()
            assert (done["outcome"], done["reason"]) == ("cancelled", "console_closed")
            assert not robot.onboarded and robot.at_rest() and robot.state == "idle"

    async def test_closing_while_a_flipper_moves(self, tmp_path) -> None:
        async with running(tmp_path, wave_s=(5.0, 5.0)) as robot, served(robot) as connect:
            ws = await connect()
            await _call(ws, "routine.run", routine="onboarding")
            await robot.rig.until(lambda: robot.p.flipper_right.moving)
            await ws.close()
            await robot.rig.until(robot.at_rest)
            assert (await robot.over())["reason"] == "console_closed"

    async def test_a_watching_console_cannot_stop_the_flippers_by_closing(self, tmp_path) -> None:
        async with running(tmp_path, wave_s=(0.5, 0.5)) as robot, served(robot) as connect:
            starter, watcher = await connect(), await connect()
            await _call(starter, "routine.run", routine="onboarding")
            await robot.rig.until(lambda: robot.p.flipper_right.moving)
            await watcher.close()
            await asyncio.sleep(0.2)
            assert robot.p.flipper_right.moving and robot.rig.of("routine.done") == []
            await starter.close()

    async def test_closing_right_after_start(self, robot, monkeypatch) -> None:
        """The command may still be running when the connection ends."""
        robot.rig.chat.store.slow_s = 0.4
        async with served(robot) as connect:
            ws = await connect()
            await ws.send(json.dumps({"type": "cmd", "id": "x", "verb": "routine.run",
                                      "args": {"routine": "onboarding"}}))
            await robot.rig.until(lambda: robot.w.running)
            await ws.close()
            done = await robot.over()
            assert done["reason"] == "console_closed" and robot.state == "idle"
        robot.rig.chat.store.slow_s = 0.0

    async def test_the_hook_that_fails_does_not_break_the_server(self, robot) -> None:
        async def _broken(_owner: Owner) -> None:
            raise RuntimeError("broken")

        async with served(robot, on_close=_broken) as connect:
            ws = await connect()
            assert (await _call(ws, "flipper.left", speed=0.4))["ok"]
            await ws.close()
            await robot.rig.until(robot.at_rest)
            again = await connect()
            assert (await _call(again, "routine.status"))["ok"]


@asynccontextmanager
async def served(robot: Robot, on_close: Any = None) -> AsyncIterator[Callable[[], Any]]:
    server = Server(
        robot.rig.dispatcher, robot.rig.bus, TokenAuth(TOKEN), bind="127.0.0.1", port=0,
        motion=robot.p.motion, on_close=on_close or robot.rig.services.connection_closed,
    )
    await server.start()
    port = server._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    try:
        yield lambda: websockets.connect(
            f"ws://127.0.0.1:{port}/", subprotocols=["bearer", TOKEN])   # type: ignore[list-item]
    finally:
        await server.stop()


async def _read(ws: Any) -> None:
    """A client that stops reading also closes late."""
    async for _ in ws:
        pass


async def _call(ws: Any, verb: str, **args: Any) -> dict[str, Any]:
    await ws.send(json.dumps({"type": "cmd", "id": verb, "verb": verb, "args": args}))
    while True:
        message = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if message["type"] == "ack" and message["id"] == verb:
            return message


# ---- starting ----


class TestStart:
    async def test_busy_while_answering(self, robot) -> None:
        robot.fake.mode = "stall"
        await robot.rig.send()
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, "The robot is answering")
        await robot.rig.ok("chat.stop")

    async def test_busy_while_waiting_runs(self, robot) -> None:
        await robot.rig.ok("research.set", waiting=True)
        robot.fake.mode = "stall"
        await robot.rig.send()
        await robot.rig.until(lambda: robot.rig.of("routine.started"))
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, "The robot is answering")
        await robot.rig.ok("chat.stop")

    @pytest.mark.parametrize("number", [1, 3])
    async def test_not_twice(self, robot, number) -> None:
        await robot.start()
        await robot.to(number)
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, MESSAGE)
        assert len(robot.rig.of("routine.started")) == 1

    @pytest.mark.parametrize("name", ["waiting", "", "Onboarding"])
    async def test_unknown_routine(self, robot, name) -> None:
        ack = await robot.rig.cmd("routine.run", routine=name)
        assert ack.code == ErrorCode.INVALID_ARGS

    async def test_storage_full(self, robot, monkeypatch) -> None:
        monkeypatch.setattr(robot.rig.chat, "free_mb", lambda: 1)
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
        assert robot.state == "idle" and robot.rig.of("routine.started") == []

    async def test_chat_unavailable(self, robot, monkeypatch) -> None:
        monkeypatch.setattr(robot.rig.chat, "available", False)
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE and robot.state == "idle"

    async def test_the_chat_cannot_be_made(self, robot, monkeypatch) -> None:
        async def _full(*_a: Any) -> None:
            raise OSError("disk")

        monkeypatch.setattr(robot.rig.chat.store, "create_chat", _full)
        ack = await robot.rig.cmd("routine.run", routine="onboarding")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
        assert (await robot.over())["outcome"] == "failed" and robot.state == "idle"

    async def test_without_the_hardware(self, tmp_path) -> None:
        with FakeOllama() as fake:
            rig = await Rig(tmp_path, fake).start()
            try:
                ack = await rig.cmd("routine.run", routine="onboarding")
                assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
            finally:
                await rig.stop()


# ---- someone else's flippers, and broken parts ----


class TestParts:
    @pytest.mark.parametrize("what", ["turning", "held"])
    async def test_a_used_flipper_is_left_alone(self, robot, what) -> None:
        if what == "turning":
            await robot.rig.ok("flipper.left", speed=0.3)
        else:
            await robot.rig.ok("servo.hold", id="left")
        robot.drives.clear()
        done = await robot.through()
        assert done["outcome"] == "done" and robot.drives == []

    async def test_a_console_stop_ends_the_flipper_movement(self, tmp_path) -> None:
        async with running(tmp_path, wave_s=(5.0, 5.0)) as robot:
            await robot.start()
            await robot.rig.until(lambda: robot.p.flipper_right.moving)
            await robot.rig.ok("flipper.stop_all")
            assert robot.at_rest()
            sent = len(robot.drives)
            await robot.to(5)
            assert (await robot.over())["outcome"] == "done"
            assert all(speed == 0 for _, speed in robot.drives[sent:])

    async def test_broken_flippers(self, robot, monkeypatch) -> None:
        drive = robot.p.servo_backend.set_speed

        async def _broken(servo_id: str, speed: float) -> None:
            if speed != 0:
                raise RuntimeError("servo fault")
            await drive(servo_id, speed)

        monkeypatch.setattr(robot.p.servo_backend, "set_speed", _broken)
        assert (await robot.through())["outcome"] == "done"
        assert robot.said() == LINES

    async def test_no_ring(self, robot, monkeypatch) -> None:
        monkeypatch.setattr(type(robot.p.ring_backend), "available", False, raising=False)
        assert (await robot.through())["outcome"] == "done"
        assert robot.rings() == []

    async def test_no_screen(self, robot, monkeypatch) -> None:
        async def _broken(_line: str) -> None:
            raise OSError("serial port gone")

        monkeypatch.setattr(robot.p.serial_backend, "write_line", _broken)
        robot.w.smile_s = 0.1
        await robot.start()
        await robot.to(4)
        assert (await robot.over())["outcome"] == "done"


# ---- research ----


class TestResearch:
    async def test_a_new_code_turns_it_on(self, robot) -> None:
        await robot.rig.ok("settings.set", onboarding=False)
        await robot.rig.ok("research.set", participant="P08")
        assert not robot.onboarded
        await robot.rig.until(lambda: len(robot.rig.of("settings.changed")) == 2)
        assert robot.rig.of("settings.changed")[-1]["onboarding"] is True

    @pytest.mark.parametrize("code", ["P07", ""])
    async def test_the_same_or_no_code_changes_nothing(self, robot, code) -> None:
        await robot.rig.ok("research.set", participant="P07")
        await robot.rig.ok("settings.set", onboarding=False)
        await robot.rig.ok("research.set", participant=code)
        assert robot.onboarded

    @pytest.mark.parametrize("number", [1, 3, 4])
    async def test_a_code_is_refused_meanwhile(self, robot, number) -> None:
        await robot.start()
        await robot.to(number)
        ack = await robot.rig.cmd("research.set", participant="P09")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, WAIT_FOR_WELCOME)
        assert WAIT_FOR_WELCOME == "Wait until the welcome has ended."
        assert (await robot.rig.ok("research.status"))["participant"] is None
        await robot.rig.ok("research.set", waiting=True)
        await robot.rig.ok("routine.skip")
        assert (await robot.rig.cmd("research.set", participant="P09")).ok

    async def test_refused_during_the_answer_with_the_same_words(self, robot) -> None:
        await robot.start()
        await robot.asking()
        robot.fake.mode = "stall"
        await robot.ask()
        ack = await robot.rig.cmd("research.set", participant="P09")
        assert ack.message == WAIT_FOR_WELCOME
        await robot.rig.ok("robot.stop_all")

    async def test_the_log(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True, participant="P07")
        result = await robot.start()
        await robot.to(4)
        await robot.wanting_smile()
        await asyncio.sleep(0.2)
        await robot.smile()
        await robot.over()
        raw = [x for x in await robot.rig.log_lines() if x["service"] == "routine"]
        assert {x["turn"] for x in raw} == {None} and {x["participant"] for x in raw} == {"P07"}
        seen = [(x["event"], x["data"]) for x in raw]
        smile = dict(seen)["smile"]
        assert set(smile) == {"seconds"} and 0.2 <= smile["seconds"] < 3.0
        assert seen == [
            ("start", {"routine": "onboarding", "run_id": result["run_id"]}),
            ("step", {"step": 1}), ("step", {"step": 2}), ("step", {"step": 3}),
            ("step", {"step": 4}), ("smile", smile), ("step", {"step": 5}),
            ("end", {"outcome": "done", "reason": None}),
        ]

    async def test_the_log_without_a_smile(self, robot) -> None:
        robot.w.smile_s = 0.1
        await robot.rig.ok("research.set", measure=True)
        await robot.start()
        await robot.to(4)
        await robot.over()
        assert ("smile", {"timeout": True}) in await robot.lines()

    async def test_nothing_is_logged_when_not_measuring(self, robot) -> None:
        await robot.through()
        assert await robot.rig.log_lines() == []

    async def test_skip_is_not_logged_when_not_measuring(self, robot) -> None:
        await robot.rig.ok("routine.skip")
        assert await robot.rig.log_lines() == []

    async def test_no_text_in_the_log(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True)
        await robot.through()
        text = json.dumps(await robot.rig.log_lines())
        assert not [line for line in LINES if line in text]

    async def test_the_question_is_marked_and_left_out(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True)
        await robot.through()
        sent = await robot.rig.send("A study question")
        await robot.rig.done(sent["turn_id"])
        starts = [x["data"] for x in await robot.rig.log_lines() if x["event"] == "turn_start"]
        assert starts[0]["onboarding"] is True and "onboarding" not in starts[1]
        for flags in ([], ["--csv"]):
            out = subprocess.run(
                [sys.executable, str(REPORT), *flags, str(robot.rig.directory / "logs")],
                capture_output=True, text=True, check=True,
            )
            assert sent["turn_id"][:8] in out.stdout
            assert out.stdout.count("console") == 1
            assert "1 welcome question(s) left out" in out.stderr

    async def test_a_spoken_question_is_marked_too(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True, waiting=True)
        await robot.start()
        await robot.asking()
        await robot.speak_to_it(press=True)
        await robot.step(4, 15.0)
        [start] = [x["data"] for x in await robot.rig.log_lines() if x["event"] == "turn_start"]
        assert start["onboarding"] is True and start["source"] == "voice"
        assert len(robot.rig.of("routine.started")) == 1

    async def test_the_report_says_nothing_without_one(self, robot) -> None:
        await robot.rig.ok("research.set", measure=True)
        sent = await robot.rig.send()
        await robot.rig.done(sent["turn_id"])
        await robot.rig.log_lines()
        out = subprocess.run(
            [sys.executable, str(REPORT), str(robot.rig.directory / "logs")],
            capture_output=True, text=True, check=True,
        )
        assert "left out" not in out.stderr and "1 turn(s)" in out.stderr

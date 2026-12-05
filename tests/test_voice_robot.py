"""Voice against the real verbs and endpoints: ``setup()`` and the chat services
on one dispatcher, wired as ``__main__`` wires them."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import websockets

from rsc_host.audio_endpoints import build_audio_in_handler, build_audio_out_handler
from rsc_host.auth import TokenAuth
from rsc_host.config import VoiceSettings
from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.motion import MotionOwners
from rsc_host.peripherals.registry import Peripherals, setup
from rsc_host.protocol import ErrorCode
from rsc_host.server import Server
from rsc_host.state import StateStore
from rsc_host.voice import VoiceIO
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts
from tests.voice_rig import FRAME, room, speech

TOKEN = "voice-test-token"
STATES = ["listening", "transcribing", "thinking", "speaking"]


class Robot:
    def __init__(self, rig: Rig, peripherals: Peripherals, stt: FakeStt,
                 tts: FakeTts, fake: FakeOllama) -> None:
        self.rig, self.p, self.stt, self.tts, self.fake = rig, peripherals, stt, tts, fake

    @property
    def state(self) -> str:
        return self.rig.services.robot.state

    async def to(self, state: str) -> str:
        """A voice turn, brought to ``state`` and kept there."""
        if state == "transcribing":
            self.stt.mode = "stall"
        elif state == "thinking":
            self.fake.mode = "stall"
        self.tts.seconds = 8.0
        turn_id = (await self.rig.ok("chat.listen"))["turn_id"]
        await self.rig.until(lambda: self.p.audio.is_listening)
        if state != "listening":
            data = room(0.6) + speech(0.6) + room(1.3)
            for at in range(0, len(data), FRAME * 2):
                if self.p.audio_backend.is_capturing():
                    self.p.audio_backend.emit_capture(data[at:at + FRAME * 2])
                await asyncio.sleep(0)
        await self.rig.until(
            lambda: [d["state"] for d in self.rig.of("robot.state")][-1:] == [state])
        return turn_id


@pytest.fixture
async def robot(tmp_path) -> AsyncIterator[Robot]:
    with FakeOllama() as fake, FakeStt() as stt, FakeTts() as tts:
        dispatcher, bus, store = Dispatcher(), EventBus(), StateStore(tmp_path)
        p = await setup(dispatcher, bus, backend="fake", state=store)
        rig = await Rig(
            tmp_path, fake, state=store, dispatcher=dispatcher, bus=bus,
            voice_settings=VoiceSettings(stt_uri=stt.uri, tts_uri=tts.uri),
            voice_io=VoiceIO.of(p),
        ).start()
        p.stop_answer = rig.services.stop_answer
        p.voice_busy = rig.services.robot.voice_busy
        try:
            yield Robot(rig, p, stt, tts, fake)
        finally:
            await rig.stop()
            await p.stop()


@pytest.mark.parametrize("state", STATES)
async def test_guard_on_the_verbs(robot, state) -> None:
    await robot.to(state)
    for verb, args in (
        ("audio.selftest", {"seconds": 0.5, "playback": False}),
        ("audio.play_url", {"url": "http://127.0.0.1:9/x.wav"}),
        ("audio.capture.tune", {"gain_db": 1.0}),
    ):
        refused = (
            verb == "audio.selftest"   # for the whole answer (VC4)
            or (state != "thinking" and (verb != "audio.capture.tune" or state == "listening"))
        )
        if refused:
            ack = await robot.rig.cmd(verb, **args)
            assert (ack.code, ack.message) == (
                ErrorCode.PERIPHERAL_BUSY, "The robot is answering"), verb
        elif verb == "audio.play_url":   # let through, to a server that isn't there
            assert (await robot.rig.cmd(verb, **args)).code == ErrorCode.INVALID_ARGS
        elif verb == "audio.capture.tune":
            assert (await robot.rig.cmd(verb, **args)).ok
    assert robot.state == state
    await robot.rig.ok("chat.stop")


async def test_sound_test_and_answers(robot) -> None:
    """VC4: refused while a typed question is answered too, allowed when idle."""
    test = {"seconds": 0.5, "settle_ms": 0, "playback": False}
    robot.fake.mode = "stall"
    await robot.rig.send()
    assert robot.state == "thinking"
    ack = await robot.rig.cmd("audio.selftest", **test)
    assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, "The robot is answering")
    assert not robot.p.audio.is_capturing
    queue = await robot.p.audio.start_capture()   # other sound paths: as before
    await robot.p.audio.stop_capture(queue)
    await robot.rig.ok("chat.stop")
    await robot.rig.until(lambda: robot.state == "idle")

    running = asyncio.create_task(robot.rig.cmd("audio.selftest", **test))
    await robot.rig.until(lambda: robot.p.audio.is_capturing)
    robot.p.audio_backend.emit_capture(room(0.2))
    assert (await running).ok


@pytest.mark.parametrize("verb", ["audio.stop_play", "audio.capture.stop"])
@pytest.mark.parametrize("state", STATES)
async def test_audio_stops_act_as_chat_stop(robot, state, verb) -> None:
    await robot.to(state)
    assert await robot.rig.ok(verb) == {}
    if state == "thinking":   # the audio isn't the turn's yet
        assert robot.state == "thinking"
        await robot.rig.ok("chat.stop")
        return
    await robot.rig.until(lambda: robot.state == "idle")


@pytest.mark.parametrize("state", STATES)
async def test_stop_all(robot, state) -> None:
    turn_id = await robot.to(state)
    result = await robot.rig.ok("robot.stop_all")
    assert "chat" in result["stopped"] and "playback" not in result["stopped"]
    assert not robot.p.audio.is_playing
    await robot.rig.until(lambda: robot.state == "idle")
    assert not robot.p.audio.is_capturing
    if state in ("listening", "transcribing"):
        assert robot.rig.of("chat.listen.done", turn_id)[0]["outcome"] == "cancelled"
        assert robot.rig.of("chat.done") == []


async def test_poweroff_during_speech(robot) -> None:
    turn_id = await robot.to("speaking")
    assert (await robot.rig.ok("system.poweroff", confirm=True, delay_s=0))["scheduled"]
    await robot.rig.until(lambda: robot.state == "idle")
    assert robot.rig.of("robot_speech.done", turn_id)[0]["outcome"] == "stopped"


async def test_unmuting_goes_through_the_usual_path(robot) -> None:
    await robot.rig.ok("audio.mic_mute", muted=True)
    await robot.to("listening")
    muted = [d["mic_muted"] for d in robot.rig.of("audio.mic_mute")]
    assert muted == [True, False]
    await robot.rig.ok("chat.stop")


async def test_a_press_during_a_sound_test_wins(robot) -> None:
    selftest = asyncio.create_task(robot.rig.cmd("audio.selftest", seconds=5))
    await robot.rig.until(lambda: robot.p.audio.is_capturing)
    await robot.to("listening")
    ack = await asyncio.wait_for(selftest, 2.0)
    assert ack.code == ErrorCode.PERIPHERAL_BUSY
    assert robot.p.audio.is_listening   # its cleanup left the question alone
    await robot.rig.ok("chat.stop")


class TestEndpoints:
    @pytest.fixture
    async def connect(self, robot):
        server = Server(robot.rig.dispatcher, robot.rig.bus, TokenAuth(TOKEN),
                        motion=MotionOwners(), bind="127.0.0.1", port=0)
        server.add_path_handler("/audio/out", build_audio_out_handler(robot.p.audio))
        server.add_path_handler("/audio/in", build_audio_in_handler(robot.p.audio))
        await server.start()
        port = server._server.sockets[0].getsockname()[1]
        yield lambda path: websockets.connect(
            f"ws://127.0.0.1:{port}{path}", subprotocols=["bearer", TOKEN])
        await server.stop()

    @pytest.mark.parametrize("path", ["/audio/out", "/audio/in"])
    @pytest.mark.parametrize("state", ["listening", "transcribing", "speaking"])
    async def test_refused(self, robot, connect, state, path) -> None:
        await robot.to(state)
        async with connect(path) as ws:
            with pytest.raises(websockets.ConnectionClosed) as closed:
                await asyncio.wait_for(ws.recv(), 2.0)
        assert closed.value.rcvd.code == 1013
        assert closed.value.rcvd.reason == "The robot is answering"
        assert robot.state == state
        await robot.rig.ok("chat.stop")

    async def test_audio_in_open_when_listening_starts(self, robot, connect) -> None:
        async with connect("/audio/in") as ws:
            await robot.rig.until(lambda: robot.p.audio.is_capturing)
            await robot.to("listening")
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 2.0)
        await asyncio.sleep(0.1)
        assert robot.p.audio.is_listening
        await robot.rig.ok("chat.stop")

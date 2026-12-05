"""``robot.stop_all`` and ``ring.status.current_params`` (step 3c).

``plans/step-3c-review.md`` §2.4 lists what these cover. The rig is what
``__main__`` builds: ``setup()`` and the chat services on one dispatcher, bus
and state store, with ``stop_answer`` wired the same way.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterator

import pytest

from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.motion import Owner, current_owner
from rsc_host.peripherals.registry import Peripherals, setup
from rsc_host.state import StateStore
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama

ALL = ["flippers", "holds", "chat", "playback", "capture", "ring", "button_led"]
YELLOW = {"r": 255, "g": 200, "b": 0}


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def robot(tmp_path, fake) -> AsyncIterator[tuple[Rig, Peripherals]]:
    dispatcher, bus, store = Dispatcher(), EventBus(), StateStore(tmp_path)
    peripherals = await setup(dispatcher, bus, backend="fake", state=store)
    rig = await Rig(tmp_path, fake, state=store, dispatcher=dispatcher, bus=bus).start()
    peripherals.stop_answer = rig.services.stop_answer
    try:
        yield rig, peripherals
    finally:
        await rig.stop()
        await peripherals.stop()


async def _answering(rig: Rig, fake: FakeOllama) -> str:
    """Start an answer that never finishes by itself; its turn id."""
    fake.mode = "stall"
    turn_id = (await rig.send())["turn_id"]
    deadline = time.monotonic() + 3.0
    while not fake.chat_requests():
        assert time.monotonic() < deadline, "the fake never got the question"
        await asyncio.sleep(0.01)
    return turn_id


async def _playing(peripherals: Peripherals) -> asyncio.Task[None]:
    """A clip that plays until it is stopped (the fake's returns at once)."""
    started = asyncio.Event()

    async def _endless(_wav: bytes) -> None:
        started.set()
        await asyncio.Event().wait()

    peripherals.audio_backend.play_wav = _endless  # type: ignore[method-assign]
    task = asyncio.create_task(peripherals.audio.play(b"clip"))
    await started.wait()
    return task


async def _start_everything(rig: Rig, fake: FakeOllama, peripherals: Peripherals) -> tuple[str, asyncio.Task[None]]:
    await rig.ok("flipper.left", speed=0.5)
    await rig.ok("servo.hold", id="right")
    await rig.ok("ring.mode", mode="solid", params=YELLOW)
    await rig.ok("button_led", mode="pulse", params={"period_ms": 2000})
    turn_id = await _answering(rig, fake)
    play = await _playing(peripherals)
    await peripherals.audio.start_capture()
    return turn_id, play


class TestStopAll:
    async def test_stops_every_part_and_publishes_each_event(self, robot, fake) -> None:
        rig, p = robot
        token = current_owner.set(Owner("tab-a"))
        try:
            turn_id, play = await _start_everything(rig, fake, p)
            assert p.motion.owned()  # the flipper and the hold are owned
            screen_before = p.serial_backend.written()
            rig.events.clear()

            result = await rig.ok("robot.stop_all")
        finally:
            current_owner.reset(token)

        assert result == {"stopped": ALL}
        done = await rig.done(turn_id)
        assert (done["outcome"], done["reason"]) == ("stopped", "stopped_by_user")
        await asyncio.wait_for(play, 1.0)

        # Nothing moves, lights, plays, records or answers, and nobody owns
        # anything that a disconnect would have to stop.
        assert [f.current_speed for f in (p.flipper_left, p.flipper_right, p.flipper_m3)] == [0, 0, 0]
        assert p.servo_backend.holding() == {}
        assert p.motion.owned() == {}
        assert p.ring.current_mode == "off" and p.ring.current_params == {}
        assert p.button_led.current_mode == "off"
        assert not p.audio.is_playing and not p.audio.is_capturing
        assert rig.chat.status()["state"] == "idle"

        # Each part's usual event.
        assert {"speed": 0.0, "enabled": True} in rig.of("flipper.left.state")
        assert rig.of("ring.mode") == [{"mode": "off", "params": {}}]
        assert rig.of("button_led.state") == [{"mode": "off", "duty": 0.0}]
        assert rig.of("audio.play.done") == [{"outcome": "cancelled", "bytes": 4}]
        assert rig.of("audio.capture.stopped") == [{}]

        # Volume, mute, mic mute, face and screen are left alone.
        assert not [e for e in rig.events if e.topic.startswith(("audio.volume", "audio.mute", "audio.mic_mute", "cyd."))]
        assert p.serial_backend.written() == screen_before

    async def test_nothing_running_succeeds_with_an_empty_list(self, robot) -> None:
        rig, _ = robot
        rig.events.clear()
        assert await rig.ok("robot.stop_all") == {"stopped": []}
        quiet = ("ring.", "button_led.", "audio.", "chat.")
        assert not [e for e in rig.events if e.topic.startswith(quiet)]

    async def test_ramp_from_rest_counts_as_moving(self, robot) -> None:
        rig, p = robot
        await rig.ok("flipper.right", speed=0.8, ramp_ms=5000)
        assert await rig.ok("robot.stop_all") == {"stopped": ["flippers"]}
        await asyncio.sleep(0.1)  # a ramp still running would move it again
        assert p.flipper_right.current_speed == 0
        assert not p.flipper_right.moving

    async def test_a_part_that_raises_does_not_stop_the_others(self, robot, fake, monkeypatch) -> None:
        rig, p = robot
        turn_id, play = await _start_everything(rig, fake, p)

        async def _broken(*_args, **_kwargs) -> None:
            raise RuntimeError("ring helper gone")

        monkeypatch.setattr(p.ring, "set_mode", _broken)
        ack = await rig.cmd("robot.stop_all")

        assert ack.ok
        assert ack.result == {"stopped": [n for n in ALL if n != "ring"]}
        assert (await rig.done(turn_id))["reason"] == "stopped_by_user"
        await asyncio.wait_for(play, 1.0)
        assert p.flipper_left.current_speed == 0
        assert p.button_led.current_mode == "off"
        assert not p.audio.is_capturing

    async def test_a_failing_answer_stop_does_not_stop_the_others(self, robot) -> None:
        rig, p = robot
        await rig.ok("flipper.left", speed=0.5)
        await rig.ok("ring.mode", mode="pulse", params=YELLOW)

        async def _broken() -> bool:
            raise RuntimeError("chat gone")

        p.stop_answer = _broken
        assert await rig.ok("robot.stop_all") == {"stopped": ["flippers", "ring"]}
        assert p.ring.current_mode == "off"

    async def test_without_chat(self, tmp_path) -> None:
        """A robot whose chat didn't start still stops everything else."""
        dispatcher = Dispatcher()
        p = await setup(dispatcher, EventBus(), backend="fake", state=StateStore(tmp_path))
        try:
            rig = Rig(tmp_path, None, dispatcher=dispatcher)
            await rig.ok("flipper.left", speed=-0.3)
            await rig.ok("button_led", mode="on")
            assert await rig.ok("robot.stop_all") == {"stopped": ["flippers", "button_led"]}
        finally:
            await p.stop()


class TestRingCurrentParams:
    async def test_after_mode_then_off(self, robot) -> None:
        rig, _ = robot
        status = await rig.ok("ring.status")
        assert status["current_params"] == {}

        await rig.ok("ring.mode", mode="solid", params=YELLOW)
        status = await rig.ok("ring.status")
        assert (status["current_mode"], status["current_params"]) == ("solid", YELLOW)

        await rig.ok("ring.mode", mode="pulse", params={"rgb": [0, 80, 255], "period_ms": 900})
        status = await rig.ok("ring.status")
        assert status["current_params"] == {"rgb": [0, 80, 255], "period_ms": 900}

        await rig.ok("ring.off")
        status = await rig.ok("ring.status")
        assert (status["current_mode"], status["current_params"]) == (None, {})

    async def test_after_mode_off(self, robot) -> None:
        rig, _ = robot
        await rig.ok("ring.mode", mode="solid", params=YELLOW)
        await rig.ok("ring.mode", mode="off")
        status = await rig.ok("ring.status")
        assert (status["current_mode"], status["current_params"]) == ("off", {})

    async def test_is_a_copy(self, robot) -> None:
        rig, _ = robot
        await rig.ok("ring.mode", mode="solid", params=dict(YELLOW))
        (await rig.ok("ring.status"))["current_params"]["r"] = 0
        assert (await rig.ok("ring.status"))["current_params"] == YELLOW

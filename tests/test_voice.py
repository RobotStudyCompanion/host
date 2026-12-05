"""Voice turns, end to end on the fake backend (``plans/step-6-voice.md`` §5)."""
from __future__ import annotations

import asyncio
import contextlib
import csv
import dataclasses
import io
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import numpy as np
import pytest

from rsc_host.protocol import ErrorCode, Event
from rsc_host.research import Sampler
from rsc_host.robot_state import HOLD_S
from rsc_host.voice import Voice
from rsc_host.voice.tts import Sound, to_rate
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts, tone
from tests.voice_rig import FRAME, VoiceRig, room, speech

REPORT = Path(__file__).resolve().parent.parent / "scripts" / "timing_report.py"
IN_ORDER = (
    "robot.state", "chat.listening", "chat.listen.done", "chat.turn",
    "robot_speech.started", "chat.done", "robot_speech.done",
)


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
def stt() -> Iterator[FakeStt]:
    with FakeStt() as f:
        yield f


@pytest.fixture
def tts() -> Iterator[FakeTts]:
    with FakeTts() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake, stt, tts) -> AsyncIterator[VoiceRig]:
    r = await VoiceRig(tmp_path, fake, stt, tts).start()
    await r.until(lambda: r.voice.stt.ready and r.voice.tts.ready)
    yield r
    await r.stop()
    assert r.backend.overlaps == []   # no capture is ever open while speaking


async def _speaking(rig: VoiceRig, tts: FakeTts, seconds: float = 5.0) -> str:
    """A spoken turn whose first sentence plays for a while; its id."""
    tts.seconds = seconds
    turn_id = await rig.ask()
    await rig.until_state("speaking")
    return turn_id


class TestTheTurn:
    async def test_button_turn_in_order(self, rig, tts) -> None:
        tts.seconds = 0.4
        rig.press()
        await rig.until_listening()
        rig.release()
        turn_id = rig.robot.turn_id
        assert rig.of("chat.listening") == [
            {"turn_id": turn_id, "conversation_id": None, "by": "button"}]
        await rig.feed(room(0.6), speech(1.0))
        await asyncio.sleep(0.03)   # past the button's debounce
        await rig.tap()   # the second press ends it
        done = await rig.spoken(turn_id)
        assert done == {"turn_id": turn_id, "outcome": "done"}
        seen = rig.topics(*IN_ORDER)
        assert seen == [
            "state:listening", "chat.listening", "state:transcribing",
            "chat.listen.done", "chat.turn", "state:thinking",
            "robot_speech.started", "state:speaking", "chat.done",
            "robot_speech.done", "state:idle",
        ]
        assert rig.of("chat.listen.done") == [{"turn_id": turn_id, "outcome": "heard"}]
        turn = rig.of("chat.turn", turn_id)[0]
        assert turn["source"] == "voice" and turn["text"] == "What is photosynthesis?"
        # One id throughout, idle excepted.
        for topic in IN_ORDER:
            for data in rig.of(topic):
                if data.get("state") != "idle":
                    assert data["turn_id"] == turn_id, topic
        chat = await rig.ok("chat.get", id=turn["conversation_id"])
        assert [m["source"] for m in chat["messages"]] == ["voice", "voice"]
        assert chat["messages"][1]["status"] == "done"

    async def test_every_sentence_is_spoken_also_the_last(self, rig, fake, tts) -> None:
        fake.answer = "One. Two is here! And three? The end."
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        assert [r["text"] for r in tts.requests] == [
            "One.", "Two is here!", "And three?", "The end."]

    async def test_slow_writing_is_still_spoken_in_whole_sentences(
        self, rig, fake, tts
    ) -> None:
        # Deltas also break after 1 s without a sentence; speech must not.
        fake.answer = "Plants make their own food."
        fake.chunk_delay = 0.45
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        assert len(rig.of("chat.delta", turn_id)) > 1
        assert [r["text"] for r in tts.requests] == ["Plants make their own food."]

    async def test_capped_answer_doesnt_speak_what_was_dropped(self, rig, fake, tts) -> None:
        fake.answer, fake.done_reason = "A whole one. And then it was cut", "length"
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        assert [r["text"] for r in tts.requests] == ["A whole one."]

    async def test_chat_done_comes_while_still_speaking(self, rig, tts) -> None:
        tts.seconds = 0.8
        turn_id = await rig.ask()
        await rig.until(lambda: rig.of("chat.done", turn_id))
        assert rig.robot.state == "speaking"
        assert (await rig.cmd("chat.send", text="Now?")).code == ErrorCode.PERIPHERAL_BUSY
        chat_id = rig.of("chat.turn", turn_id)[0]["conversation_id"]
        assert (await rig.ok("chat.get", id=chat_id))["streaming"] is None
        status = await rig.ok("chat.status")
        assert (status["state"], status["turn_id"]) == ("speaking", turn_id)
        await rig.spoken(turn_id)

    async def test_pipelining_one_stream(self, rig, fake, tts) -> None:
        fake.answer = "First sentence. Second sentence. Third sentence."
        tts.seconds = 0.8
        turn_id = await rig.ask()
        await rig.until(lambda: rig.of("robot_speech.started", turn_id))
        started = time.monotonic()
        await rig.until(lambda: len(tts.requests) >= 2)
        assert time.monotonic() - started < 0.6   # the first is still playing
        await rig.spoken(turn_id)
        assert len(rig.of("audio.stream.started")) == 1
        assert len(rig.backend.streamed()) == 1
        # All three sounds, end to end (silence between them is allowed).
        assert rig.backend.streamed()[0]["total_bytes"] >= 3 * int(0.8 * 48000) * 2

    async def test_silence_fills_the_gap(self, rig, fake, tts) -> None:
        fake.answer = "One. Two."
        tts.seconds, tts.mode, tts.delay = 0.2, "slow", 1.0
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        [stream] = rig.backend.streamed()
        assert len(rig.of("audio.stream.started")) == 1
        # 0.4 s of sound and about 0.8 s of silence, not seconds of it.
        seconds = stream["total_bytes"] / (48000 * 2)
        assert 0.9 < seconds < 1.8

    async def test_nothing_is_written_to_disk(self, rig, tmp_path) -> None:
        before = {p.name for p in tmp_path.rglob("*")}
        await rig.spoken(await rig.ask())
        new = {p.name for p in tmp_path.rglob("*")} - before
        assert not [n for n in new if not n.startswith("chats.db")], new

    async def test_responsive(self, rig) -> None:
        await rig.ok("research.set", measure=True)
        await rig.spoken(await rig.ask())
        [end] = [x for x in await rig.log_lines() if x["event"] == "turn_end"]
        assert end["data"]["worst_lag_ms"] < 50


class TestPlaybackRate:
    """VC1: what reaches the speaker is at the sound card's rate."""

    @pytest.mark.parametrize(("rate", "channels"), [(22050, 1), (48000, 1), (22050, 2)])
    async def test_the_stream(self, rig, fake, tts, rate, channels) -> None:
        fake.answer = "One."
        tts.rate, tts.channels, tts.seconds = rate, channels, 0.5
        await rig.spoken(await rig.ask())
        [stream] = rig.backend.streamed()
        assert (stream["samplerate"], stream["channels"], stream["sample_width"]) == (
            48000, channels, 2)
        frames = np.frombuffer(b"".join(stream["chunks"]), "<i2").reshape(-1, channels)
        if rate == 48000:   # byte for byte
            assert frames.tobytes()[:24000 * 2] == tone(0.5, rate=48000)
        # The sound, and perhaps a little silence while the answer ends.
        voiced = np.flatnonzero(frames[:, 0])
        assert abs(int(voiced[-1]) - 24000) < 150
        power = np.abs(np.fft.rfft(frames[:24000, 0].astype(float)))
        assert abs(power.argmax() / 0.5 - 220) <= 2   # the pitch is right
        if channels == 2:   # each channel on its own, in its place
            assert np.abs(frames[:, 0] + frames[:, 1]).max() <= 1

    async def test_the_devices_rate_is_the_target(self, rig, tts) -> None:
        rig.voice.tts.playback_rate = 44100
        await rig.spoken(await rig.ask())
        assert rig.backend.streamed()[0]["samplerate"] == 44100

    def test_the_setting_reaches_it(self, rig) -> None:
        assert rig.voice.tts.playback_rate == 48000
        voice = Voice(dataclasses.replace(rig.voice_io, playback_rate=96000), rig.voice_settings)
        assert voice.tts.playback_rate == 96000

    @pytest.mark.parametrize("channels", [1, 2])
    def test_whole_sound(self, channels) -> None:
        ramp = np.repeat(np.arange(-2000, 2000, 2, dtype="<i2"), channels)
        out = to_rate(Sound(ramp.tobytes(), 24000, channels), 48000)
        got = np.frombuffer(out.pcm, "<i2").reshape(-1, channels)
        assert out.format == (48000, channels) and len(got) == 4000
        assert (np.diff(got[:-1], axis=0) == 1).all()   # every step in place: no clicks

    def test_unchanged_full_scale_and_empty(self) -> None:
        same = Sound(b"\x01\x02", 48000, 1)
        assert to_rate(same, 48000) is same
        loud = np.array([32767, -32768] * 500, dtype="<i2")
        got = np.frombuffer(to_rate(Sound(loud.tobytes(), 22050, 1), 48000).pcm, "<i2")
        assert got[0] == 32767 and got.min() >= -32768 and len(got) == round(1000 * 48000 / 22050)
        assert to_rate(Sound(b"", 22050, 1), 48000).pcm == b""
        assert len(to_rate(Sound(b"\0" * 7, 22050, 1), 44100).pcm) == 12   # half a sample dropped

    def test_takes_milliseconds(self) -> None:
        sound = Sound(tone(3.0), 22050, 1)
        started = time.perf_counter()
        to_rate(sound, 48000)
        assert time.perf_counter() - started < 0.05


class TestListening:
    async def test_silence_ends_it(self, rig) -> None:
        await rig.ok("research.set", measure=True)
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        [end] = [x for x in await rig.log_lines()
                 if (x["service"], x["event"]) == ("listen", "end")]
        assert end["data"]["how"] == "silence"
        assert 0.9 < end["data"]["voiced_s"] < 1.1

    async def test_a_pause_under_a_second_doesnt_end_it(self, rig) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.5), room(0.8), speech(0.5), room(0.8))
        assert rig.robot.state == "listening"
        await rig.ok("chat.stop")

    async def test_room_noise_never_starts_speech(self, rig, stt) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(5.0))
        assert rig.robot.state == "listening"
        await rig.ok("chat.listen.stop")
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "nothing"
        assert stt.requests == []

    async def test_a_knock_doesnt_start_it(self, rig) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.06), room(3.0))
        assert rig.robot.state == "listening"
        await rig.ok("chat.stop")

    async def test_the_click_at_the_start_is_ignored(self, rig, stt) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.feed(speech(0.3, 30000), room(0.3), speech(1.0, 400), room(1.3))
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"

    async def test_talking_from_the_first_moment_is_heard(self, rig) -> None:
        # The room's level is taken from speech, then lowered by the pause after.
        await rig.tap()
        await rig.until_listening()
        await rig.feed(speech(1.5), room(1.3))
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"

    @pytest.mark.parametrize("start", ["zeros", "quiet", "burst"])
    async def test_first_recording_ends_on_silence(self, rig, start, caplog) -> None:
        # F11: the sound card is still starting, then a room at -45 dBFS.
        caplog.set_level("INFO", logger="rsc_host.voice.listen")
        await rig.ok("research.set", measure=True)
        first = {"zeros": bytes(48000), "quiet": room(0.8, 5.0), "burst": speech(0.45, 30000)}
        await rig.tap()
        await rig.until_listening()
        noise = 32768 * 10 ** (-45 / 20)
        for part in (first[start], room(0.5, noise), speech(1.0, 5000), room(1.4, noise)):
            await rig.feed(part)
            await asyncio.sleep(0.05)
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"
        [end] = [x["data"] for x in await rig.log_lines()
                 if (x["service"], x["event"]) == ("listen", "end")]
        assert end["how"] == "silence"
        assert "question ended (silence): room -4" in caplog.text
        await rig.ok("chat.stop")

    async def test_talking_until_the_press_in_a_quiet_room(self, rig) -> None:
        await rig.ok("chat.listen")
        await rig.until_listening()
        await rig.feed(room(0.9, 10.0), speech(1.0))
        await rig.ok("chat.listen.stop")
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"

    async def test_nothing_heard(self, rig, stt) -> None:
        before = len(rig.duties())
        await rig.tap()
        await rig.until_listening()
        turn_id = rig.robot.turn_id
        await rig.feed(room(0.6), speech(0.2), room(1.3))
        await rig.until(lambda: rig.states()[-1:] == ["idle"])
        assert rig.of("chat.listen.done") == [{"turn_id": turn_id, "outcome": "nothing"}]
        assert rig.of("chat.turn") == [] and stt.requests == []
        await asyncio.sleep(0.8)
        # On while listening, off, three blinks, off again.
        assert rig.duties()[before:] == [1.0, 0.0] + [1.0, 0.0] * 3 + [0.0]

    async def test_empty_text_is_nothing_heard(self, rig, stt) -> None:
        stt.text = "   "
        await rig.ask()
        assert rig.of("chat.listen.done")[0]["outcome"] == "nothing"
        assert rig.of("chat.turn") == []

    async def test_what_reaches_speech_to_text(self, rig, stt) -> None:
        await rig.tap()
        await rig.until_listening()
        # A 3 kHz tone in the first 0.3 s only: it must be gone.
        t = np.arange(int(48000 * 0.3)) / 48000
        tone = (20000 * np.sin(2 * np.pi * 3000 * t)).astype("<i2").tobytes()
        await rig.feed(tone, room(0.3), speech(1.0), room(1.3))
        await rig.until(lambda: stt.requests)
        [sent] = stt.requests
        assert (sent["rate"], sent["width"], sent["channels"]) == (16000, 2, 1)
        samples = np.frombuffer(sent["pcm"], "<i2").astype(float)
        assert abs(len(samples) / 16000 - 2.3) < 0.05   # 2.6 s less 0.3 s
        power = np.abs(np.fft.rfft(samples))
        hz = np.fft.rfftfreq(len(samples), 1 / 16000)
        assert power[(hz > 2900) & (hz < 3100)].max() < power.max() / 200
        assert abs(hz[power.argmax()] - 220) < 3

    async def test_records_at_48_khz_and_puts_the_rate_back(self, rig) -> None:
        assert rig.backend.capture_config()["stream_rate"] == 16000
        await rig.tap()
        await rig.until_listening()
        assert rig.backend.capture_config()["stream_rate"] == 48000
        with pytest.raises(Exception, match="The robot is answering"):
            rig.audio.retune(gain_db=3.0)
        await rig.ok("chat.stop")
        await rig.until(lambda: not rig.audio.is_capturing)
        assert rig.backend.capture_config()["stream_rate"] == 16000
        assert rig.backend.rates == [48000]
        assert rig.audio.retune(gain_db=3.0)["gain_db"] == 3.0

    async def test_microphone_that_ends_by_itself(self, rig) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.5))
        rig.audio._capture_queue.put_nowait(b"")
        await rig.until(lambda: rig.states()[-1:] == ["idle"])
        assert rig.of("chat.listen.done")[0] | {"turn_id": 0} == {
            "turn_id": 0, "outcome": "failed", "reason": "capture_failed"}

    async def test_microphone_that_wont_open(self, rig, monkeypatch) -> None:
        async def _broken(_callback) -> None:
            raise RuntimeError("no arecord")

        monkeypatch.setattr(rig.backend, "start_capture", _broken)
        ack = await rig.ok("chat.listen")
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done") == [
            {"turn_id": ack["turn_id"], "outcome": "failed", "reason": "capture_failed"}]
        assert not rig.robot.busy
        assert rig.backend.capture_config()["stream_rate"] == 16000


async def test_cap_ends_it(tmp_path, fake, stt, tts) -> None:
    rig = await VoiceRig(tmp_path, fake, stt, tts, listen_max_s=1.0).start()
    try:
        await rig.ok("research.set", measure=True)
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(1.0))
        await rig.until(lambda: rig.of("chat.listen.done"), 3.0)
        turn_id = rig.of("chat.listen.done")[0]["turn_id"]
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"
        await rig.spoken(turn_id)
        [end] = [x for x in await rig.log_lines()
                 if (x["service"], x["event"]) == ("listen", "end")]
        assert end["data"]["how"] == "cap"
    finally:
        await rig.stop()


class TestWhichChat:
    async def test_console_names_its_chat(self, rig) -> None:
        first = (await rig.send())["conversation_id"]
        await rig.until(lambda: not rig.robot.busy)
        other = (await rig.send("Another?"))["conversation_id"]
        await rig.until(lambda: not rig.robot.busy)
        assert rig.chat.active_id == other
        turn_id = await rig.ask(by="console", conversation_id=first)
        assert rig.of("chat.listening")[0] == {
            "turn_id": turn_id, "conversation_id": first, "by": "console"}
        assert rig.of("chat.turn", turn_id)[0]["conversation_id"] == first
        assert rig.of("chat.turn", turn_id)[0]["new_chat"] is False

    async def test_console_blank_starts_a_new_chat(self, rig) -> None:
        first = (await rig.send())["conversation_id"]
        await rig.until(lambda: not rig.robot.busy)
        turn_id = await rig.ask(by="console")
        turn = rig.of("chat.turn", turn_id)[0]
        assert turn["new_chat"] is True and turn["conversation_id"] != first

    async def test_button_continues_the_current_chat_for_an_hour(self, rig) -> None:
        first = (await rig.send())["conversation_id"]
        await rig.until(lambda: not rig.robot.busy)
        turn_id = await rig.ask()
        assert rig.of("chat.turn", turn_id)[0]["conversation_id"] == first
        await rig.spoken(turn_id)
        rig.chat.last_turn_end -= 3601
        turn_id = await rig.ask()
        assert rig.of("chat.turn", turn_id)[0]["new_chat"] is True

    async def test_button_after_a_restart_starts_a_new_chat(
        self, tmp_path, fake, stt, tts
    ) -> None:
        one = await VoiceRig(tmp_path, fake, stt, tts).start()
        await one.send()
        await one.until(lambda: not one.robot.busy)
        await one.stop()
        two = await VoiceRig(tmp_path, fake, stt, tts, startup_count=8).start()
        try:
            turn_id = await two.ask()
            assert two.of("chat.turn", turn_id)[0]["new_chat"] is True
        finally:
            await two.stop()

    async def test_unknown_chat(self, rig) -> None:
        ack = await rig.cmd("chat.listen", conversation_id="nope")
        assert ack.code == ErrorCode.INVALID_ARGS
        assert not rig.robot.busy and rig.of("chat.listening") == []


class TestTriggers:
    async def test_second_chat_listen_ends_the_question(self, rig) -> None:
        one = await rig.ok("chat.listen")
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6))
        assert await rig.ok("chat.listen") == one
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0] == {"turn_id": one["turn_id"], "outcome": "heard"}
        assert len(rig.of("chat.listening")) == 1

    async def test_button_ends_a_consoles_question(self, rig) -> None:
        await rig.ok("chat.listen")
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6))
        await rig.tap()
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"

    async def test_listen_stop(self, rig) -> None:
        assert await rig.ok("chat.listen.stop") == {"stopped": False}
        ack = await rig.ok("chat.listen")
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6))
        assert await rig.ok("chat.listen.stop", turn_id="other") == {"stopped": False}
        assert await rig.ok("chat.listen.stop", turn_id=ack["turn_id"]) == {"stopped": True}
        assert await rig.ok("chat.listen.stop") == {"stopped": False}
        await rig.until(lambda: rig.of("chat.listen.done"))
        assert rig.of("chat.listen.done")[0]["outcome"] == "heard"

    async def test_busy(self, rig, fake) -> None:
        fake.mode = "stall"
        await rig.send()
        ack = await rig.cmd("chat.listen")
        assert (ack.code, ack.message) == (ErrorCode.PERIPHERAL_BUSY, "The robot is answering")
        await rig.ok("chat.stop")

    async def test_busy_while_speaking(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        assert (await rig.cmd("chat.listen")).code == ErrorCode.PERIPHERAL_BUSY
        assert (await rig.cmd("chat.send", text="Hi?")).code == ErrorCode.PERIPHERAL_BUSY
        await rig.ok("chat.stop")
        await rig.spoken(turn_id)

    async def test_participant_refused_while_listening(self, rig) -> None:
        await rig.ok("chat.listen")
        ack = await rig.cmd("research.set", participant="P01")
        assert ack.code == ErrorCode.PERIPHERAL_BUSY
        await rig.ok("chat.stop")

    async def test_storage_full_refuses(self, rig, monkeypatch) -> None:
        monkeypatch.setattr(rig.chat, "free_mb", lambda: 50)
        ack = await rig.cmd("chat.listen")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE and "Storage full" in ack.message
        before = len(rig.duties())
        await rig.tap()
        await asyncio.sleep(0.2)
        assert len(rig.duties()) == before and not rig.robot.busy

    async def test_heard_but_not_saved(self, rig, monkeypatch) -> None:
        from rsc_host.chat.store import StorageFullError

        async def _full(*_args, **_kwargs):
            raise StorageFullError("disk full")

        monkeypatch.setattr(rig.chat.store, "add_question", _full)
        turn_id = await rig.ask()
        assert rig.of("chat.listen.done") == [
            {"turn_id": turn_id, "outcome": "failed", "reason": "storage_full"}]
        assert rig.of("chat.turn") == [] and not rig.robot.busy


class TestButton:
    async def test_held_while_speaking_stops_at_once(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        rig.press()
        pressed = time.monotonic()
        await rig.until(lambda: rig.of("robot_speech.done", turn_id), 3.0)
        took = time.monotonic() - pressed
        assert HOLD_S - 0.1 < took < HOLD_S + 0.5
        rig.release()
        done = await rig.spoken(turn_id)
        assert done["outcome"] == "stopped"
        assert rig.backend.streamed() == ()   # cut mid-word, never finished

    async def test_held_while_listening_cancels(self, rig, stt) -> None:
        await rig.tap()
        await rig.until_listening()
        turn_id = rig.robot.turn_id
        await rig.feed(room(0.6), speech(0.6))
        rig.press()
        await rig.until(lambda: rig.of("chat.listen.done"), 3.0)
        rig.release()
        assert rig.of("chat.listen.done") == [{"turn_id": turn_id, "outcome": "cancelled"}]
        await rig.until_state("idle")
        assert stt.requests == [] and rig.of("chat.turn") == []

    async def test_holding_the_press_that_starts_it_changes_nothing(self, rig) -> None:
        rig.press()
        await rig.until_listening()
        await asyncio.sleep(HOLD_S + 0.2)
        assert rig.robot.state == "listening"
        rig.release()
        await asyncio.sleep(0.1)
        assert rig.robot.state == "listening"
        await rig.ok("chat.stop")

    @pytest.mark.parametrize("state", ["transcribing", "thinking", "speaking"])
    async def test_short_press_while_busy(self, rig, fake, stt, tts, state) -> None:
        await rig.ok("research.set", measure=True)
        if state == "transcribing":
            stt.mode = "stall"
        elif state == "thinking":
            fake.mode = "stall"
        tts.seconds = 5.0
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6), room(1.3))
        await rig.until_state(state)
        before, states = len(rig.duties()), rig.states()
        await rig.tap()
        await asyncio.sleep(0.75)
        assert rig.states() == states
        assert rig.duties()[before:] == [1.0, 0.0] * 3 + [0.0]
        pressed = [x["data"]["state"] for x in await rig.log_lines() if x["event"] == "button"]
        assert pressed == ["idle", state]
        await rig.ok("chat.stop")
        await rig.until_state("idle")

    @pytest.mark.parametrize("state", ["transcribing", "thinking"])
    async def test_held_press_stops_every_busy_state(self, rig, fake, stt, state) -> None:
        (stt if state == "transcribing" else fake).mode = "stall"
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6), room(1.3))
        await rig.until_state(state)
        rig.press()
        await rig.until_state("idle", 3.0)
        rig.release()
        if state == "transcribing":
            assert rig.of("chat.listen.done")[0]["outcome"] == "cancelled"
            assert rig.of("chat.turn") == []
        else:
            assert rig.of("chat.done")[0]["reason"] == "stopped_by_user"


class TestLight:
    async def test_on_while_listening_then_back(self, rig) -> None:
        await rig.led.set_mode("on", {"duty": 0.3})
        await rig.until(lambda: rig.of("button_led.state"))
        events = len(rig.of("button_led.state"))
        await rig.tap()
        await rig.until_listening()
        await rig.until(lambda: rig.duties()[-1] == 1.0)
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        assert rig.duties()[-1] == 0.3
        assert rig.led.current_mode == "on"
        assert len(rig.of("button_led.state")) == events   # consoles don't see cues

    async def test_a_pattern_comes_back(self, rig) -> None:
        await rig.led.set_mode("pulse", {"period_ms": 200})
        await rig.tap()
        await rig.until_listening()
        await asyncio.sleep(0.1)
        assert set(rig.duties()[-1:]) == {1.0}
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        count = len(rig.duties())
        await asyncio.sleep(0.2)
        assert len(rig.duties()) > count + 2 and rig.led.current_mode == "pulse"

    async def test_a_mode_set_meanwhile_shows_after(self, rig) -> None:
        await rig.tap()
        await rig.until_listening()
        await rig.led.set_mode("on", {"duty": 0.5})
        assert rig.duties()[-1] == 1.0
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        assert rig.duties()[-1] == 0.5


class TestStops:
    async def test_chat_stop_while_listening(self, rig) -> None:
        ack = await rig.ok("chat.listen")
        await rig.until_listening()
        assert await rig.ok("chat.stop") == {"stopped": True}
        await rig.until_state("idle")
        assert rig.of("chat.listen.done") == [
            {"turn_id": ack["turn_id"], "outcome": "cancelled"}]
        assert not rig.audio.is_capturing and rig.of("chat.done") == []

    async def test_chat_stop_while_transcribing(self, rig, stt) -> None:
        stt.mode = "stall"
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6), room(1.3))
        await rig.until(lambda: stt.requests)
        assert await rig.ok("chat.stop") == {"stopped": True}
        await rig.until_state("idle")
        assert rig.of("chat.listen.done")[0]["outcome"] == "cancelled"
        assert stt.closed.wait(1.0)   # the connection was dropped
        assert (await rig.ok("chat.list"))["chats"] == []

    async def test_chat_stop_while_thinking(self, rig, fake) -> None:
        fake.mode = "stall"
        turn_id = await rig.ask()
        await rig.until_state("thinking")
        assert await rig.ok("chat.stop") == {"stopped": True}
        await rig.spoken(turn_id)
        assert rig.of("chat.done", turn_id)[0]["outcome"] == "stopped"
        assert rig.of("robot_speech.done") == []   # nothing was ever said

    async def test_chat_stop_while_speaking_and_writing(self, rig, fake, tts) -> None:
        fake.mode, fake.stall_after_chunks = "stall_after", 20
        turn_id = await _speaking(rig, tts)
        before = time.monotonic()
        assert await rig.ok("chat.stop") == {"stopped": True}
        assert time.monotonic() - before < 0.5 and not rig.audio.is_playing
        done = await rig.spoken(turn_id)
        assert done == {"turn_id": turn_id, "outcome": "stopped"}
        answer = rig.of("chat.done", turn_id)[0]
        assert answer["outcome"] == "stopped" and answer["text"]   # the text is kept

    async def test_chat_stop_after_the_writing(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        await rig.until(lambda: rig.of("chat.done", turn_id))
        assert await rig.ok("chat.stop", turn_id=turn_id) == {"stopped": True}
        assert await rig.ok("chat.stop") == {"stopped": False}
        done = await rig.spoken(turn_id)
        assert done["outcome"] == "stopped"
        assert [d["outcome"] for d in rig.of("chat.done", turn_id)] == ["done"]

    async def test_stop_before_the_first_sound(self, rig, tts) -> None:
        tts.mode = "stall"
        turn_id = await rig.ask()
        await rig.until(lambda: tts.requests)
        assert await rig.ok("chat.stop") == {"stopped": True}
        await rig.spoken(turn_id)
        assert rig.of("robot_speech.started") == [] == rig.of("robot_speech.done")
        assert rig.states()[-2:] == ["thinking", "idle"]

    async def test_deleting_the_chat_being_spoken(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        chat_id = rig.of("chat.turn", turn_id)[0]["conversation_id"]
        await rig.until(lambda: rig.of("chat.done", turn_id))
        await rig.ok("chat.delete", id=chat_id)
        assert not rig.robot.busy
        assert rig.of("robot_speech.done", turn_id)[0]["outcome"] == "stopped"
        assert (await rig.ok("chat.list"))["chats"] == []

    async def test_deleting_the_chat_being_listened_for(self, rig) -> None:
        chat_id = (await rig.send())["conversation_id"]
        await rig.until(lambda: not rig.robot.busy)
        await rig.ok("chat.listen", conversation_id=chat_id)
        await rig.until_listening()
        await rig.ok("chat.delete", id=chat_id)
        assert rig.of("chat.listen.done")[0]["outcome"] == "cancelled"
        assert (await rig.ok("chat.list"))["chats"] == []

    async def test_poweroff_during_speech(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        await rig.bus.publish(
            Event(topic="system.poweroff", source="host", data={"pending": True}))
        done = await rig.spoken(turn_id)
        assert done["outcome"] == "stopped" and not rig.audio.is_playing

    async def test_daemon_stop_during_speech(self, tmp_path, fake, stt, tts) -> None:
        rig = await VoiceRig(tmp_path, fake, stt, tts).start()
        turn_id = await _speaking(rig, tts)
        before = time.monotonic()
        await rig.stop()
        assert time.monotonic() - before < 1.5
        assert rig.of("robot_speech.done", turn_id) or not rig.audio.is_playing

    async def test_a_new_turn_after_a_stop(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        await rig.ok("chat.stop")
        await rig.spoken(turn_id)
        tts.seconds = 0.2
        again = await rig.ask()
        assert (await rig.spoken(again))["outcome"] == "done"


class TestMutes:
    async def test_press_unmutes_the_mic(self, rig) -> None:
        await rig.backend.set_mic_mute(True)
        await rig.tap()
        await rig.until_listening()
        assert rig.of("audio.mic_mute") == [{"mic_muted": False}]
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        assert (await rig.backend.get_mic_mute())["mic_muted"] is False
        assert len(rig.of("audio.mic_mute")) == 1

    async def test_console_unmutes_the_mic_too(self, rig) -> None:
        await rig.ok("research.set", measure=True)
        await rig.backend.set_mic_mute(True)
        await rig.ok("chat.listen")
        await rig.until_listening()
        assert len(rig.of("audio.mic_mute")) == 1
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        [start] = [x for x in await rig.log_lines()
                   if (x["service"], x["event"]) == ("listen", "start")]
        assert start["data"] == {"by": "console", "conversation_id": None, "unmuted": True}

    async def test_unmuted_mic_isnt_touched(self, rig) -> None:
        await rig.ok("chat.listen")
        await rig.until_listening()
        assert rig.of("audio.mic_mute") == []
        await rig.ok("chat.stop")

    async def test_speaker_muted_is_text_only(self, rig, tts) -> None:
        await rig.ok("research.set", measure=True)
        await rig.backend.set_mute(True)
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        assert tts.requests == [] and rig.of("robot_speech.started") == []
        assert "speaking" not in rig.states()
        assert rig.of("chat.done", turn_id)[0]["outcome"] == "done"
        [end] = [x["data"] for x in await rig.log_lines() if x["event"] == "turn_end"]
        assert (end["spoken"], end["not_spoken"]) == (False, "muted")
        assert (await rig.backend.get_volume())["muted"] is True

    async def test_muted_is_decided_at_the_first_sentence(self, rig, fake, tts) -> None:
        fake.first_delay = 0.4
        turn_id = await rig.ask()
        await rig.until_state("thinking")
        await rig.backend.set_mute(True)
        await rig.spoken(turn_id)
        assert tts.requests == []


class TestSpeakTyped:
    async def test_off_by_default(self, rig, tts) -> None:
        await rig.ok("research.set", measure=True)
        turn_id = (await rig.send())["turn_id"]
        await rig.done(turn_id)
        assert tts.requests == [] and rig.states() == ["thinking", "idle"]
        [end] = [x["data"] for x in await rig.log_lines() if x["event"] == "turn_end"]
        assert (end["spoken"], end["not_spoken"]) == (False, "not_requested")

    async def test_on(self, rig, tts) -> None:
        assert (await rig.ok("settings.set", speak_typed=True))["speak_typed"] is True
        await rig.until(lambda: rig.of("settings.changed"))
        assert rig.of("settings.changed")[-1]["speak_typed"] is True
        turn_id = (await rig.send())["turn_id"]
        await rig.spoken(turn_id)
        assert rig.states() == ["thinking", "speaking", "idle"]
        assert len(tts.requests) == 3
        assert rig.of("chat.turn", turn_id)[0]["source"] == "console"

    async def test_kept_across_a_restart(self, tmp_path, rig) -> None:
        from rsc_host.settings import Settings
        from rsc_host.state import StateStore

        await rig.ok("settings.set", speak_typed=True)
        assert Settings(StateStore(tmp_path), rig.bus).speak_typed is True


class TestServicesDown:
    async def test_stt_down(self, rig, stt) -> None:
        stt.stop()
        before = len(rig.duties())
        ack = await rig.cmd("chat.listen")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
        assert "Speech to text is not running" in ack.message
        await rig.tap()
        await asyncio.sleep(0.4)
        assert len(rig.duties()) == before   # DT5: no blink
        assert rig.of("robot.state") == [] and rig.of("chat.listening") == []
        voice = (await rig.ok("chat.status"))["voice"]
        assert voice["stt"]["ready"] is False and voice["stt"]["error"] == "stt_unavailable"
        assert voice["tts"] == {"ready": True, "name": "fake-tts"}

    async def test_a_press_finds_it_back_at_once(self, rig, stt) -> None:
        stt.stop()
        assert (await rig.cmd("chat.listen")).code == ErrorCode.PERIPHERAL_UNAVAILABLE
        stt.start()
        await rig.ok("chat.listen")
        assert rig.voice.stt.ready
        await rig.ok("chat.stop")

    async def test_found_by_the_regular_check(self, rig, stt, tts) -> None:
        # The check repeats for as long as the host runs, ready or not.
        rig.voice.check_s = 0.1
        await rig.voice.stop()
        await rig.voice.start()
        tts.stop()
        await rig.until(lambda: not rig.voice.tts.ready)
        tts.start()
        await rig.until(lambda: rig.voice.tts.ready)
        seen = stt.describes
        await asyncio.sleep(0.4)
        assert stt.describes > seen
        # Not while a turn runs: the service may be working.
        await rig.ok("chat.listen")
        await rig.until_listening()
        await asyncio.sleep(0.15)
        seen = stt.describes
        await asyncio.sleep(0.4)
        assert stt.describes == seen
        await rig.ok("chat.stop")

    def test_the_regular_check_is_every_30_s(self) -> None:
        from rsc_host.voice import CHECK_S

        assert CHECK_S == 30.0

    @pytest.mark.parametrize("mode", ["fail", "cut"])
    async def test_stt_fails_on_the_question(self, rig, stt, mode) -> None:
        stt.mode = mode
        turn_id = await rig.ask()
        assert rig.of("chat.listen.done") == [
            {"turn_id": turn_id, "outcome": "failed", "reason": "stt_unavailable"}]
        await rig.until_state("idle")
        assert rig.of("chat.turn") == [] and not rig.robot.busy

    async def test_stt_too_slow(self, rig, stt, monkeypatch) -> None:
        monkeypatch.setattr("rsc_host.voice.stt.ANSWER_S", 0.3)
        stt.mode = "stall"
        await rig.ask()
        assert rig.of("chat.listen.done")[0]["reason"] == "stt_unavailable"

    @pytest.mark.parametrize("mode", ["fail", "cut", "down", "stopped"])
    async def test_tts_down(self, rig, tts, mode) -> None:
        if mode == "stopped":
            tts.stop()
        else:
            tts.mode = mode
        turn_id = await rig.ask()
        done = await rig.spoken(turn_id)
        assert done == {"turn_id": turn_id, "outcome": "failed", "reason": "tts_unavailable"}
        answer = rig.of("chat.done", turn_id)[0]
        assert answer["outcome"] == "done" and answer["text"].endswith("oxygen.")
        assert "speaking" not in rig.states() and rig.states()[-1] == "idle"
        assert rig.voice.tts.status()["ready"] is False

    async def test_tts_fails_after_the_first_sentence(self, rig, fake, tts) -> None:
        fake.mode, fake.slow_delay = "slow", 0.12
        turn_id = await rig.ask()
        await rig.until(lambda: rig.of("robot_speech.started", turn_id))
        tts.mode = "fail"
        done = await rig.spoken(turn_id)
        assert (done["outcome"], done["reason"]) == ("failed", "tts_unavailable")
        assert rig.of("chat.done", turn_id)[0]["outcome"] == "done"
        assert rig.states()[-1] == "idle"

    async def test_playback_fails(self, rig, monkeypatch) -> None:
        async def _broken(_chunks, **_kwargs) -> None:
            raise RuntimeError("aplay exited 1")

        monkeypatch.setattr(rig.backend, "stream_pcm", _broken)
        turn_id = await rig.ask()
        done = await rig.spoken(turn_id)
        assert (done["outcome"], done["reason"]) == ("failed", "playback_failed")
        assert rig.of("chat.done", turn_id)[0]["outcome"] == "done"
        assert rig.states()[-1] == "idle"

    async def test_llm_down_says_nothing(self, rig, fake, tts) -> None:
        fake.mode = "404"
        turn_id = await rig.ask()
        await rig.spoken(turn_id)
        assert rig.of("chat.done", turn_id)[0]["reason"] == "model_missing"
        assert tts.requests == [] and rig.of("robot_speech.done") == []


class TestGuard:
    async def _refused(self, rig) -> None:
        for call in (
            lambda: rig.audio.play(b"wav"),
            lambda: rig.audio.start_capture(),
            lambda: rig.audio.stream(None, samplerate=16000, channels=1, preempt=True),
        ):
            with pytest.raises(Exception, match="The robot is answering"):
                await call()

    async def test_while_listening(self, rig) -> None:
        await rig.ok("chat.listen")
        await rig.until_listening()
        await self._refused(rig)
        await rig.ok("chat.stop")
        await rig.until_state("idle")
        await rig.audio.play(b"wav")

    async def test_while_transcribing(self, rig, stt) -> None:
        stt.mode = "stall"
        await rig.tap()
        await rig.until_listening()
        await rig.feed(room(0.6), speech(0.6), room(1.3))
        await rig.until_state("transcribing")
        await self._refused(rig)
        await rig.ok("chat.stop")

    async def test_while_speaking(self, rig, tts) -> None:
        turn_id = await _speaking(rig, tts)
        await self._refused(rig)
        assert rig.audio.is_playing
        await rig.ok("chat.stop")
        await rig.spoken(turn_id)

    async def test_allowed_while_thinking(self, rig, fake) -> None:
        fake.mode = "stall"
        await rig.ask()
        await rig.until_state("thinking")
        await rig.audio.play(b"wav")
        queue = await rig.audio.start_capture()
        await rig.audio.stop_capture(queue)
        await rig.ok("chat.stop")

    async def test_listening_takes_over_a_recording_and_a_clip(self, rig) -> None:
        theirs = await rig.audio.start_capture()

        async def _endless():
            while True:
                yield b"\0" * 640
                await asyncio.sleep(0.01)

        clip = asyncio.create_task(
            rig.audio.stream(_endless(), samplerate=16000, channels=1))
        await rig.until(lambda: rig.audio.is_playing)
        await rig.ok("chat.listen")
        await rig.until_listening()
        assert theirs.get_nowait() == b""          # their session ended cleanly
        assert not rig.audio.is_playing
        await rig.audio.stop_capture(theirs)       # its cleanup ends nothing of ours
        assert rig.audio.is_listening
        await clip
        await rig.ok("chat.stop")

    async def test_speech_takes_over_a_recording(self, rig, fake, tts) -> None:
        fake.first_delay = 0.5
        turn_id = await rig.ask()
        await rig.until_state("thinking")
        theirs = await rig.audio.start_capture()
        await rig.spoken(turn_id)
        assert theirs.get_nowait() == b"" and not rig.audio.is_capturing


class TestLog:
    async def test_every_line_and_the_report(self, rig, fake, tts, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(Sampler, "read", lambda self: {
            "cpu_percent": 87.5, "mem_used_mb": 2900, "cpu_temp_c": 61.2,
            "cpu_freq_mhz": 1800.0, "throttled": "0x0",
        })
        fake.answer = "One. Two."
        tts.seconds = 0.4
        await rig.ok("research.set", measure=True, participant="P07")
        await rig.tap()
        await rig.until_listening()
        # In real time, so that the times in the log make sense.
        data = room(0.6) + speech(0.6) + room(1.2)
        for at in range(0, len(data), FRAME * 2):
            rig.backend.emit_capture(data[at:at + FRAME * 2])
            await asyncio.sleep(0.02)
        await rig.until(lambda: rig.of("chat.turn"))
        turn_id = rig.of("chat.turn")[0]["turn_id"]
        await rig.spoken(turn_id)
        lines = [x for x in await rig.log_lines() if x["turn"] == turn_id]
        by = {}
        for x in lines:
            by.setdefault((x["service"], x["event"]), []).append(x)
            assert x["participant"] == "P07"
        assert set(by) >= {
            ("listen", "start"), ("listen", "user_speech_start"),
            ("listen", "user_speech_end"), ("listen", "end"), ("stt", "start"),
            ("stt", "end"), ("chat", "turn_start"), ("speak", "sentence"),
            ("speak", "robot_speech_start"), ("speak", "robot_speech_end"),
            ("chat", "turn_end"),
        }

        def one(service: str, event: str) -> dict:
            [line] = by[(service, event)]
            return line

        assert one("listen", "start")["data"] == {
            "by": "button", "conversation_id": None, "unmuted": False}
        end = one("listen", "end")
        assert end["data"]["how"] == "silence" and set(end["data"]) == {
            "how", "audio_s", "voiced_s"}
        # The user's last sound, about 1.0 s before the recording ended.
        assert 0.7 < end["seconds"] - one("listen", "user_speech_end")["seconds"] < 1.4
        spoke = (one("listen", "user_speech_end")["seconds"]
                 - one("listen", "user_speech_start")["seconds"])
        assert 0.4 < spoke < 1.0
        assert set(one("stt", "start")["data"]) == {"audio_s"}
        assert one("stt", "end")["data"] == {"characters": 23, "empty": False}
        assert one("chat", "turn_start")["data"]["source"] == "voice"
        sentences = [x["data"] for x in by[("speak", "sentence")]]
        assert [s["index"] for s in sentences] == [0, 1]
        assert all(set(s) == {"index", "characters", "synth_s", "waited_s"} for s in sentences)
        assert sentences[0]["waited_s"] < 0.1 < sentences[1]["waited_s"]
        assert one("speak", "robot_speech_end")["data"] == {"outcome": "done", "sentences": 2}
        assert one("chat", "turn_end")["data"]["spoken"] is True
        assert one("chat", "turn_end")["seconds"] > one("speak", "robot_speech_end")["seconds"]
        # Timings only, never the words (L1).
        raw = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl"))
        assert "photosynthesis" not in raw and "Two." not in raw
        [header] = [x["data"] for x in await rig.log_lines() if x["event"] == "header"]
        assert header["stt"] == {"name": "fake-stt", "version": "0.0.0"}
        assert header["tts"] == {"name": "fake-tts", "version": "0.0.0"}

        out = subprocess.run(
            [sys.executable, str(REPORT), "--csv", str(tmp_path / "logs")],
            capture_output=True, text=True, check=True,
        ).stdout
        [row] = list(csv.DictReader(io.StringIO(out)))
        assert row["source"] == "voice" and row["spoken"] == "on"
        assert [k for k, v in row.items() if v == "—"] == ["reason", "wait s", "actions"], row
        for column in ("talk→text", "text→1st", "1st→sound", "sound→last", "submit→talked",
                       "stt s", "tts s"):
            assert float(row[column]) >= 0, column
        assert float(row["submit→talked"]) > 1.0   # from the user's last sound

    async def test_nothing_when_not_measuring(self, rig) -> None:
        await rig.spoken(await rig.ask())
        assert await rig.log_lines() == []


async def test_status_before_the_services_answer(tmp_path, fake) -> None:
    """Without the hardware (a chat-only rig) listening is refused, not broken."""
    from tests.chat_rig import Rig

    rig = await Rig(tmp_path, fake).start()
    try:
        ack = await rig.cmd("chat.listen")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
        with contextlib.suppress(AssertionError):
            await rig.until(lambda: rig.services.voice.stt.error, 1.0)
        voice = (await rig.ok("chat.status"))["voice"]
        assert voice["stt"] == {"ready": False, "error": "stt_unavailable"}
    finally:
        await rig.stop()

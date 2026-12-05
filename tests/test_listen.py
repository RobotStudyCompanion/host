"""When a spoken question starts and ends, by loudness alone (V3a, V3b)."""
from __future__ import annotations

import math

import numpy as np
import pytest

from rsc_host.config import VoiceSettings
from rsc_host.voice.listen import (
    FLOOR_DBFS,
    WINDOW_S,
    Loudness,
    Recording,
    level_dbfs,
    to_stt_rate,
)


def judge(*parts: tuple[float, float]) -> Loudness:
    """(seconds, dBFS) after (seconds, dBFS)."""
    loudness, at = Loudness(), 0.0
    for seconds, level in parts:
        for _ in range(round(seconds / WINDOW_S)):
            at += WINDOW_S
            loudness.add(level, at)
    return loudness


class TestLoudness:
    def test_room_is_the_quieter_half_of_the_first_0_2_s(self) -> None:
        assert judge((0.1, -40.0), (0.1, -55.0)).room == -55.0
        assert judge((0.14, -40.0)).room is None

    def test_9_db_above_the_room_is_loud(self) -> None:
        assert judge((0.2, -45.0), (0.5, -36.1)).voice_started is None
        assert judge((0.2, -45.0), (0.5, -36.0)).voice_started == pytest.approx(0.2)

    def test_never_below_the_floor(self) -> None:
        assert FLOOR_DBFS == -50.0
        assert judge((0.2, -90.0), (0.5, -51.0), (0.2, -90.0)).voice_started is None
        assert judge((0.2, -90.0), (0.5, -50.0), (0.2, -90.0)).voice_started is not None

    def test_digital_silence(self) -> None:
        silent = level_dbfs(np.zeros(960, dtype="<i2"))
        assert math.isfinite(silent)
        assert judge((0.2, silent), (0.5, -30.0), (0.2, -70.0)).voice_started is not None

    def test_0_1_s_in_a_row_starts_it(self) -> None:
        assert judge((0.2, -58.0), (0.08, -30.0), (0.2, -58.0)).voice_started is None
        assert judge((0.2, -58.0), (0.1, -30.0)).voice_started is not None

    def test_two_knocks_dont(self) -> None:
        assert judge((0.2, -58.0), *[(0.06, -30.0), (0.1, -58.0)] * 5).voice_started is None

    def test_voiced_and_end(self) -> None:
        got = judge((0.2, -58.0), (0.5, -30.0), (0.4, -58.0), (0.3, -30.0), (0.6, -58.0))
        assert got.voiced_s == pytest.approx(0.8)
        assert got.voice_ended == pytest.approx(1.4)
        assert got.quiet_for(2.0) == pytest.approx(0.6)

    def test_a_quieter_room_later_judges_it_all_again(self) -> None:
        got = judge((1.0, -30.0), (0.4, -58.0))
        assert got.room == -58.0
        assert got.voice_started == pytest.approx(0.0, abs=1e-9)
        assert got.voiced_s == pytest.approx(1.0)
        assert got.voice_ended == pytest.approx(1.0)

    def test_a_louder_room_later_doesnt_raise_it(self) -> None:
        assert judge((0.2, -58.0), (2.0, -45.0)).room == -58.0

    @pytest.mark.parametrize(("seconds", "heard"), [(0.28, False), (0.3, True)])
    def test_minimum(self, seconds, heard) -> None:
        got = judge((0.2, -58.0), (seconds, -30.0))
        rec = Recording("silence", False, b"", got.voiced_s, None, None)
        assert rec.heard is heard


class TestFirstRecording:
    """F11: a sound card that is still starting must not set the room's level."""

    ROOM, VOICE = -45.0, -25.0

    def ends(self, *start: tuple[float, float], room: float = ROOM) -> tuple[bool, Loudness]:
        """A start, a second of room, 2 s of voice, then room to the cap."""
        loudness, at = Loudness(), 0.0
        for seconds, level in (*start, (1.0, room), (2.0, self.VOICE), (11.0, room)):
            for _ in range(round(seconds / WINDOW_S)):
                at += WINDOW_S
                loudness.add(level, at)
                if loudness.quiet_for(at) >= 1.0 - WINDOW_S / 2:
                    return True, loudness
        return False, loudness

    @pytest.mark.parametrize("start", [
        [],
        [(0.04, -120.0)], [(0.1, -120.0)], [(0.5, -120.0)], [(1.0, -120.0)],   # zeros
        [(0.6, -80.0)], [(0.6, -65.0)],                                       # very quiet
        [(0.5, -120.0), (0.02, -10.0), (0.3, -120.0)],                        # a click in it
    ])
    def test_quiet_start_ends_on_silence(self, start) -> None:
        ended, got = self.ends(*start)
        assert ended and got.room == self.ROOM
        assert got.voiced_s == pytest.approx(2.0)

    def test_loud_start_ends_on_silence(self) -> None:
        # The room comes down again after a burst. The burst counts as sound.
        ended, got = self.ends((0.2, -5.0))
        assert ended and got.room == self.ROOM

    def test_zeros_in_the_middle(self) -> None:
        got = judge((0.5, self.ROOM), (0.2, -120.0), (1.0, self.ROOM))
        assert got.room == self.ROOM and got.voice_started is None

    def test_nobody_speaks_after_a_quiet_start(self) -> None:
        got = judge((0.6, -120.0), (14.0, self.ROOM))
        assert got.voice_started is None

    @pytest.mark.parametrize("room", [-60.0, -65.0, -80.0])
    def test_a_truly_quiet_room(self, room) -> None:
        ended, got = self.ends(room=room)
        assert ended and got.voiced_s == pytest.approx(2.0)

    def test_a_press_with_no_pause_in_a_quiet_room(self) -> None:
        got = judge((0.6, -65.0), (1.5, self.VOICE))
        assert got.voice_started is None   # only their voice to go by, so far
        got.pressed()
        assert got.voiced_s == pytest.approx(1.5)


class TestResampling:
    def test_length_and_empty(self) -> None:
        assert len(to_stt_rate(bytes(48000 * 2))) == 16000 * 2
        assert to_stt_rate(b"") == b""

    @pytest.mark.parametrize(("hz", "kept"), [(300, True), (3000, True), (6000, True),
                                              (10000, False), (15000, False)])
    def test_low_pass(self, hz, kept) -> None:
        t = np.arange(48000) / 48000
        pcm = (10000 * np.sin(2 * np.pi * hz * t)).astype("<i2").tobytes()
        out = np.frombuffer(to_stt_rate(pcm), "<i2").astype(float)[500:-500]
        rms = math.sqrt(float((out**2).mean()))
        assert (rms > 6500) if kept else (rms < 100)


class TestSettings:
    def test_defaults(self, monkeypatch) -> None:
        for name in ("STT_URI", "TTS_URI", "LISTEN_MAX_S"):
            monkeypatch.delenv(f"RSC_HOST_{name}", raising=False)
        assert VoiceSettings.from_env() == VoiceSettings(
            "tcp://127.0.0.1:10300", "tcp://127.0.0.1:10200", 15.0)

    def test_from_env(self, monkeypatch) -> None:
        monkeypatch.setenv("RSC_HOST_STT_URI", "tcp://10.0.0.5:1234")
        monkeypatch.setenv("RSC_HOST_LISTEN_MAX_S", "20")
        got = VoiceSettings.from_env()
        assert (got.stt_uri, got.listen_max_s) == ("tcp://10.0.0.5:1234", 20.0)

    @pytest.mark.parametrize("bad", [
        "http://127.0.0.1:10300", "tcp://127.0.0.1", "10300", "tcp://h:99999", "tcp://h:x"])
    def test_bad_address(self, monkeypatch, bad) -> None:
        monkeypatch.setenv("RSC_HOST_TTS_URI", bad)
        with pytest.raises(ValueError, match="RSC_HOST_TTS_URI"):
            VoiceSettings.from_env()

    @pytest.mark.parametrize("bad", ["0", "-1", "soon"])
    def test_bad_cap(self, monkeypatch, bad) -> None:
        monkeypatch.setenv("RSC_HOST_LISTEN_MAX_S", bad)
        with pytest.raises(ValueError, match="RSC_HOST_LISTEN_MAX_S"):
            VoiceSettings.from_env()

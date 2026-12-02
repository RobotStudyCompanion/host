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
        assert judge((0.2, -90.0), (0.5, -51.0)).voice_started is None
        assert judge((0.2, -90.0), (0.5, -50.0)).voice_started is not None

    def test_digital_silence(self) -> None:
        silent = level_dbfs(np.zeros(960, dtype="<i2"))
        assert math.isfinite(silent)
        assert judge((0.2, silent), (0.5, -30.0)).voice_started is not None

    def test_0_1_s_in_a_row_starts_it(self) -> None:
        assert judge((0.2, -60.0), (0.08, -30.0), (0.2, -60.0)).voice_started is None
        assert judge((0.2, -60.0), (0.1, -30.0)).voice_started is not None

    def test_two_knocks_dont(self) -> None:
        assert judge((0.2, -60.0), *[(0.06, -30.0), (0.1, -60.0)] * 5).voice_started is None

    def test_voiced_and_end(self) -> None:
        got = judge((0.2, -60.0), (0.5, -30.0), (0.4, -60.0), (0.3, -30.0), (0.6, -60.0))
        assert got.voiced_s == pytest.approx(0.8)
        assert got.voice_ended == pytest.approx(1.4)
        assert got.quiet_for(2.0) == pytest.approx(0.6)

    def test_a_quieter_room_later_judges_it_all_again(self) -> None:
        got = judge((1.0, -30.0), (0.4, -60.0))
        assert got.room == -60.0
        assert got.voice_started == pytest.approx(0.0, abs=1e-9)
        assert got.voiced_s == pytest.approx(1.0)
        assert got.voice_ended == pytest.approx(1.0)

    def test_a_louder_room_later_doesnt_raise_it(self) -> None:
        assert judge((0.2, -60.0), (2.0, -45.0)).room == -60.0

    @pytest.mark.parametrize(("seconds", "heard"), [(0.28, False), (0.3, True)])
    def test_minimum(self, seconds, heard) -> None:
        got = judge((0.2, -60.0), (seconds, -30.0))
        rec = Recording("silence", False, b"", got.voiced_s, None, None)
        assert rec.heard is heard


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

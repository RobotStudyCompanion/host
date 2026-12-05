"""Research mode: switches, participant code, the log, and its reader (L5)."""
from __future__ import annotations

import csv
import io
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from rsc_host.events import EventBus
from rsc_host.protocol import ErrorCode, Event
from rsc_host.research import Research, Sampler
from rsc_host.state import StateStore, bump_startup_count
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama

REPORT = Path(__file__).resolve().parent.parent / "scripts" / "timing_report.py"
TOP_KEYS = {"time", "seconds", "startup_count", "participant", "service", "event", "turn", "data"}


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake) -> AsyncIterator[Rig]:
    r = await Rig(tmp_path, fake).start()
    yield r
    await r.stop()


class TestSwitches:
    async def test_status_shape(self, rig) -> None:
        status = await rig.ok("research.status")
        assert status == {
            "measure": False, "waiting": False, "participant": None, "log_ok": True,
            "log_file": None, "free_mb": status["free_mb"], "startup_count": 7,
        }
        assert isinstance(status["free_mb"], int)

    async def test_switches_survive_restart_code_doesnt(self, rig, tmp_path) -> None:
        result = await rig.ok("research.set", measure=True, waiting=True, participant="P07")
        assert (result["measure"], result["waiting"], result["participant"]) == (True, True, "P07")
        again = Research(StateStore(tmp_path), EventBus(), 8)
        assert (again.measure, again.waiting, again.participant) == (True, True, None)

    @pytest.mark.parametrize("code", ["has space", "x" * 17, "Kevin!", "ä"])
    async def test_bad_code(self, rig, code) -> None:
        assert (await rig.cmd("research.set", participant=code)).code == ErrorCode.INVALID_ARGS

    async def test_good_codes_and_clearing(self, rig) -> None:
        for code in ("P07", "a-b_C9", "x" * 16):
            assert (await rig.ok("research.set", participant=code))["participant"] == code
        assert (await rig.ok("research.set", participant=""))["participant"] is None

    async def test_code_while_busy_refused(self, rig, fake) -> None:
        fake.mode = "stall"
        r = await rig.send()
        ack = await rig.cmd("research.set", participant="P08")
        assert ack.code == ErrorCode.PERIPHERAL_BUSY
        assert ack.message == "The robot is answering"
        # Switches alone are fine while busy.
        assert (await rig.ok("research.set", measure=True))["measure"] is True
        await rig.ok("chat.stop")
        await rig.done(r["turn_id"])

    async def test_new_code_clears_current_chat(self, rig) -> None:
        r = await rig.send()
        await rig.done(r["turn_id"])
        assert rig.chat.active_id == r["conversation_id"]
        await rig.ok("research.set", participant="P07")
        await rig.until(lambda: rig.of("chat.active")[-1] == {"conversation_id": None})
        assert (await rig.ok("chat.status"))["active_id"] is None
        # The same code again changes nothing; clearing the code clears too.
        r2 = await rig.send()
        await rig.done(r2["turn_id"])
        n = len(rig.of("chat.active"))
        await rig.ok("research.set", participant="P07")
        assert len(rig.of("chat.active")) == n
        await rig.ok("research.set", participant="")
        await rig.until(lambda: rig.of("chat.active")[-1] == {"conversation_id": None})

    async def test_changed_event(self, rig) -> None:
        await rig.ok("research.set", waiting=True)
        await rig.until(lambda: rig.of("research.changed"))
        assert rig.of("research.changed")[0]["waiting"] is True


class TestLog:
    async def test_nothing_logged_when_off(self, rig) -> None:
        r = await rig.send()
        await rig.done(r["turn_id"])
        assert await rig.log_lines() == []
        assert not (rig.directory / "logs").exists()

    async def test_turn_lines_and_shape(self, rig) -> None:
        await rig.ok("research.set", measure=True, participant="P07")
        r = await rig.send()
        await rig.done(r["turn_id"])
        lines = await rig.log_lines()
        assert all(set(x) == TOP_KEYS for x in lines)
        assert all(x["startup_count"] == 7 for x in lines)
        events = [x["event"] for x in lines if x["turn"] == r["turn_id"]]
        assert events == ["turn_start", "state", "llm_request", "llm_first_token",
                          "llm_end", "turn_end", "state"]
        assert {x["participant"] for x in lines} == {"P07"}
        header = next(x for x in lines if x["event"] == "header")["data"]
        assert header["model"] == "qwen3:1.7b"
        assert header["options"]["options"] == {"num_ctx": 2048, "num_predict": 200}
        assert header["ollama_version"] == "0.0.0-fake"
        assert header["participant"] == "P07"
        # No chat text in the log (L1).
        for path in (rig.directory / "logs").glob("*.jsonl"):
            assert "photosynthesis" not in path.read_text().lower()
        assert (rig.directory / "logs" / "startup-0007-01.jsonl").exists()

    async def test_turn_logs_to_its_end_after_switched_off(self, rig, fake) -> None:
        await rig.ok("research.set", measure=True)
        fake.chunk_delay = 0.05
        r = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"))
        await rig.ok("research.set", measure=False)
        await rig.done(r["turn_id"])
        events = [x["event"] for x in await rig.log_lines() if x["turn"] == r["turn_id"]]
        assert "turn_end" in events and "llm_end" in events

    async def test_button_press_logged_with_state(self, rig) -> None:
        await rig.ok("research.set", measure=True)
        await rig.bus.publish(Event(topic="button.press", source="host", data={"pin": 23}))
        await rig.until(lambda: rig.of("button.press"))
        lines = [x for x in await rig.log_lines() if x["event"] == "button"]
        assert lines and lines[0]["data"] == {"state": "idle", "pin": 23}

    async def test_unwritable_log_folder(self, rig, fake) -> None:
        (rig.directory / "logs").write_text("not a folder")
        await rig.ok("research.set", measure=True)
        await rig.research.writer.drain()
        status = await rig.ok("research.status")
        assert status["log_ok"] is False and status["log_error"]
        await rig.until(lambda: any(not e["log_ok"] for e in rig.of("research.changed")))
        r = await rig.send()
        assert (await rig.done(r["turn_id"]))["outcome"] == "done"

    async def test_below_floor_stops_log(self, rig, monkeypatch) -> None:
        import rsc_host.research as research

        monkeypatch.setattr(research, "free_mb", lambda _d: 100)
        await rig.ok("research.set", measure=True)
        await rig.research.writer.drain()
        status = await rig.ok("research.status")
        assert status["log_ok"] is False and "storage full" in status["log_error"]
        monkeypatch.setattr(research, "free_mb", lambda _d: 10_000)
        rig.research.log("system", "sample", data={})
        await rig.research.writer.drain()
        assert (await rig.ok("research.status"))["log_ok"] is True
        lost = [x for x in await rig.log_lines() if x["event"] == "log_error"]
        assert lost and lost[0]["data"]["lost_lines"] >= 1

    async def test_rotation(self, rig) -> None:
        rig.research.writer.part_bytes = 600
        await rig.ok("research.set", measure=True)
        for _ in range(3):
            r = await rig.send()
            await rig.done(r["turn_id"])
        await rig.research.writer.drain()
        names = sorted(p.name for p in (rig.directory / "logs").glob("*.jsonl"))
        assert names[:2] == ["startup-0007-01.jsonl", "startup-0007-02.jsonl"]
        assert all(p.stat().st_size <= 600 or p.read_text().count("\n") == 1
                   for p in (rig.directory / "logs").glob("*.jsonl"))


class TestStartupCount:
    def test_raised_every_start(self, tmp_path) -> None:
        store = StateStore(tmp_path)
        assert [bump_startup_count(store) for _ in range(3)] == [1, 2, 3]
        assert (tmp_path / "startup_count.json").exists()

    def test_none_without_store(self) -> None:
        assert bump_startup_count(StateStore("/proc/rsc-host-test-not-writable")) is None


class TestReader:
    async def test_report_prints_every_column(self, rig, tmp_path, monkeypatch) -> None:
        # The fake robot has no sensors; stand in for what a Pi reports.
        monkeypatch.setattr(Sampler, "read", lambda self: {
            "cpu_percent": 87.5, "mem_used_mb": 2900, "cpu_temp_c": 61.2,
            "cpu_freq_mhz": 1800.0, "throttled": "0x0",
        })
        await rig.ok("research.set", measure=True, participant="P07")
        r = await rig.send()
        await rig.done(r["turn_id"])
        await rig.research.writer.drain()

        copied = tmp_path / "copied"
        shutil.copytree(rig.directory / "logs", copied)
        out = subprocess.run(
            [sys.executable, str(REPORT), "--csv", str(copied)],
            capture_output=True, text=True, check=True,
        ).stdout
        rows = list(csv.DictReader(io.StringIO(out)))
        assert len(rows) == 1
        row = rows[0]
        empty = sorted(k for k, v in row.items() if v == "—")
        # A typed question that isn't read aloud has no speech columns, and
        # with the waiting switch off there are no waiting columns. A done turn
        # has no reason, which also prints as "—".
        assert row["outcome"] == "done" and row["spoken"] == "not_requested"
        assert empty == sorted([
            "reason", "talk→text", "text→1st", "1st→sound", "sound→last",
            "submit→talked", "stt s", "tts s", "wait s", "actions",
        ]), row
        assert row["participant"] == "P07"
        assert row["outcome"] == "done"
        assert row["turn"] == r["turn_id"][:8]
        assert row["temp °C"] == "61.2" and row["throttled"] == "0x0"

        table = subprocess.run(
            [sys.executable, str(REPORT), str(copied)],
            capture_output=True, text=True, check=True,
        ).stdout
        assert table.splitlines()[0].startswith("startup")
        assert len(table.strip().splitlines()) == 2

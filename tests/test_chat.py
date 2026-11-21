"""Chat (step 3): turns, events, stopping, failures, saving and deleting.

Against :class:`tests.fake_ollama.FakeOllama` on a free port, with the state
folder in ``tmp_path``. ``plans/step-3-chat.md`` §2 lists what these cover.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator

import pytest

from rsc_host.chat.service import drop_unfinished, make_title, split_sentences
from rsc_host.protocol import ErrorCode
from rsc_host.state import StateStore
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama

THREE = "First sentence here. Second sentence here. Third sentence here.\n"


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake) -> AsyncIterator[Rig]:
    r = await Rig(tmp_path, fake).start()
    yield r
    await r.stop()


async def _wait_for_request(fake: FakeOllama, n: int = 1, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while len(fake.chat_requests()) < n:
        assert time.monotonic() < deadline, "the fake never got the question"
        await asyncio.sleep(0.01)


# ---- a turn ----


class TestTurn:
    async def test_streams_in_order(self, rig, fake) -> None:
        fake.answer = THREE
        result = await rig.send()
        assert result["new_chat"] is True
        turn_id, chat_id = result["turn_id"], result["conversation_id"]
        assert len(turn_id) == 32 and len(chat_id) == 32  # uuid4().hex, never row ids
        done = await rig.done(turn_id)

        topics = [e.topic for e in rig.events if e.topic.startswith(("chat.", "robot."))]
        assert topics[:4] == ["chat.turn", "chat.active", "chat.updated", "robot.state"]
        assert topics[-3:] == ["chat.done", "robot.state", "chat.updated"]
        assert rig.of("robot.state")[0] == {"state": "thinking", "turn_id": turn_id}
        assert rig.of("robot.state")[-1] == {"state": "idle"}

        turn = rig.of("chat.turn")[0]
        assert turn == {
            "turn_id": turn_id, "conversation_id": chat_id, "text": "What is photosynthesis?",
            "source": "console", "new_chat": True, "title": "What is photosynthesis?",
            "files": [],
        }
        deltas = rig.of("chat.delta", turn_id)
        assert [d["index"] for d in deltas] == [0, 1, 2]
        assert deltas[0]["text"] == "First sentence here. "
        assert done == {
            "turn_id": turn_id, "conversation_id": chat_id, "outcome": "done",
            "text": THREE.strip(), "truncated": False,
        }

    async def test_answer_row_goes_streaming_then_done(self, rig, fake) -> None:
        fake.answer = THREE
        fake.chunk_delay = 0.05
        result = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"))
        rows = sqlite3.connect(rig.directory / "chats.db").execute(
            "SELECT role, status FROM messages ORDER BY id").fetchall()
        assert rows == [("user", "done"), ("assistant", "streaming")]
        await rig.done(result["turn_id"])
        rows = sqlite3.connect(rig.directory / "chats.db").execute(
            "SELECT role, status, text FROM messages ORDER BY id").fetchall()
        assert rows[1] == ("assistant", "done", THREE.strip())

    async def test_question_to_named_chat(self, rig) -> None:
        first = await rig.send("One?")
        await rig.done(first["turn_id"])
        second = await rig.send("Two?", conversation_id=first["conversation_id"])
        assert second["new_chat"] is False
        assert second["conversation_id"] == first["conversation_id"]
        await rig.done(second["turn_id"])
        # The current chat didn't move, so no second chat.active.
        assert len(rig.of("chat.active")) == 1

    async def test_without_conversation_id_always_new(self, rig) -> None:
        a = await rig.send("One?")
        await rig.done(a["turn_id"])
        b = await rig.send("Two?")
        assert b["new_chat"] is True and b["conversation_id"] != a["conversation_id"]
        await rig.done(b["turn_id"])
        assert rig.of("chat.active")[-1] == {"conversation_id": b["conversation_id"]}

    async def test_bad_args(self, rig) -> None:
        for args in ({"text": ""}, {"text": "   \n"}, {"text": "x" * 2001}, {}):
            ack = await rig.cmd("chat.send", **args)
            assert ack.code == ErrorCode.INVALID_ARGS, args
        ack = await rig.cmd("chat.send", text="hi", conversation_id="nope")
        assert ack.code == ErrorCode.INVALID_ARGS
        assert "unknown chat" in (ack.message or "")
        assert rig.chat.robot.state == "idle"
        assert (await rig.ok("chat.send", text="x" * 2000))["turn_id"]

    async def test_second_send_is_busy_and_publishes_nothing(self, rig, fake) -> None:
        fake.mode = "stall"
        first = await rig.send()
        await _wait_for_request(fake)
        before = len(rig.events)
        ack = await rig.cmd("chat.send", text="Me too?")
        assert ack.code == ErrorCode.PERIPHERAL_BUSY
        assert ack.message == "The robot is answering"
        await asyncio.sleep(0.05)
        assert len(rig.events) == before
        await rig.ok("chat.stop")
        await rig.done(first["turn_id"])

    async def test_think_is_stripped(self, rig, fake) -> None:
        fake.answer = "<think>\nLet me think.\n</think>\n\nPlants make food. From light."
        result = await rig.send()
        done = await rig.done(result["turn_id"])
        assert done["text"] == "Plants make food. From light."
        assert all("think" not in d["text"] for d in rig.of("chat.delta"))

    async def test_options_are_fixed(self, rig, fake) -> None:
        result = await rig.send()
        await rig.done(result["turn_id"])
        warm = fake.requests[0]
        body = fake.chat_requests()[0]
        for request in (warm, body):
            assert request["think"] is False
            assert request["keep_alive"] == -1
            assert request["options"] == {"num_ctx": 2048, "num_predict": 200}
            assert request["stream"] is True
        assert warm["messages"] == []

    async def test_one_second_without_a_sentence_end(self, rig, fake) -> None:
        fake.answer = "one two three four five six seven eight nine ten"
        fake.chunk_delay = 0.25
        result = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"), 3.0)
        assert not rig.of("chat.done")  # sent before the end, by the 1 s rule
        done = await rig.done(result["turn_id"])
        assert done["text"] == fake.answer


class TestCap:
    async def test_unfinished_sentence_dropped(self, rig, fake) -> None:
        fake.answer = "Plants use light. They make sugar. And then they"
        fake.done_reason = "length"
        result = await rig.send()
        done = await rig.done(result["turn_id"])
        assert done["outcome"] == "done"
        assert done["truncated"] is True
        assert done["text"] == "Plants use light. They make sugar."
        page = await rig.ok("chat.get", id=result["conversation_id"])
        assert page["messages"][-1]["truncated"] is True

    def test_no_finished_sentence_keeps_text(self) -> None:
        assert drop_unfinished("a long answer without any end") == "a long answer without any end"
        assert drop_unfinished("Done. ") == "Done."
        assert drop_unfinished('He said "go." And then') == 'He said "go."'

    def test_sentences(self) -> None:
        assert split_sentences("A. B! C? D\nE") == (["A. ", "B! ", "C? ", "D\n"], "E")
        assert split_sentences("3.5 is a number.") == ([], "3.5 is a number.")

    def test_title(self) -> None:
        assert make_title("x" * 42) == "x" * 42
        assert make_title("x" * 43) == "x" * 40 + "…"


# ---- stopping and failing ----


class TestStop:
    async def test_stop_during_stall(self, rig, fake) -> None:
        fake.mode = "stall"
        result = await rig.send()
        await _wait_for_request(fake)
        t0 = time.monotonic()
        assert await rig.ok("chat.stop") == {"stopped": True}
        done = await rig.done(result["turn_id"], timeout=0.5)
        assert time.monotonic() - t0 < 0.5
        assert done["outcome"] == "stopped"
        assert done["reason"] == "stopped_by_user"
        assert fake.closed.wait(1.0), "the fake never saw its connection closed"

    async def test_stop_keeps_text_so_far(self, rig, fake) -> None:
        fake.mode = "stall_after"
        fake.answer = "Part one is here. Part two never comes."
        fake.stall_after_chunks = 4  # "Part", " one", " is", " here."
        result = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"))
        await rig.ok("chat.stop", turn_id=result["turn_id"])
        done = await rig.done(result["turn_id"])
        assert done["outcome"] == "stopped"
        assert done["text"] == "Part one is here."

    async def test_stop_wrong_turn_or_idle(self, rig, fake) -> None:
        assert await rig.ok("chat.stop") == {"stopped": False}
        fake.mode = "stall"
        result = await rig.send()
        assert await rig.ok("chat.stop", turn_id="other") == {"stopped": False}
        assert await rig.ok("chat.stop", turn_id=result["turn_id"]) == {"stopped": True}
        await rig.done(result["turn_id"])

    async def test_power_event_stops_with_restart(self, rig, fake) -> None:
        from rsc_host.protocol import Event

        fake.mode = "stall"
        result = await rig.send()
        await _wait_for_request(fake)
        await rig.bus.publish(Event(topic="system.reboot", source="host", data={"pending": True}))
        done = await rig.done(result["turn_id"])
        assert (done["outcome"], done["reason"]) == ("stopped", "restart")

    async def test_service_stop_ends_turn_with_restart(self, tmp_path, fake) -> None:
        rig = await Rig(tmp_path, fake).start()
        fake.mode = "stall"
        result = await rig.send()
        await _wait_for_request(fake)
        t0 = time.monotonic()
        await rig.services.stop()
        assert time.monotonic() - t0 < 1.0
        done = rig.of("chat.done", result["turn_id"])[0]
        assert (done["outcome"], done["reason"]) == ("stopped", "restart")
        rig.services = None
        await rig.stop()


FAILURES = [
    # (fake mode, settings, outcome, reason)
    ("cut", {}, "failed", "error"),
    ("404", {}, "failed", "model_missing"),
    ("down", {}, "failed", "llm_unavailable"),
]


class TestFailures:
    @pytest.mark.parametrize("mode,extra,outcome,reason", FAILURES)
    async def test_failure_ends_turn(self, rig, fake, mode, extra, outcome, reason) -> None:
        fake.mode = mode
        result = await rig.send()
        done = await rig.done(result["turn_id"])
        assert (done["outcome"], done["reason"]) == (outcome, reason)
        assert rig.of("robot.state")[-1] == {"state": "idle"}
        assert (await rig.ok("chat.status"))["state"] == "idle"
        assert len(rig.of("chat.done", result["turn_id"])) == 1
        # Saved as an answer row too, so a console opened later sees it.
        page = await rig.ok("chat.get", id=result["conversation_id"])
        last = page["messages"][-1]
        assert (last["role"], last["status"], last["reason"]) == ("assistant", "failed", reason)

    async def test_cut_keeps_text_so_far(self, rig, fake) -> None:
        fake.mode = "cut"
        fake.cut_after_chunks = 4
        fake.answer = "Part one is here. Then it stops."
        result = await rig.send()
        done = await rig.done(result["turn_id"])
        assert (done["outcome"], done["reason"]) == ("failed", "error")
        assert done["text"] == "Part one is here."

    async def test_timeout(self, rig, fake) -> None:
        rig.chat.turn_timeout_s = 0.3
        fake.mode = "stall"
        result = await rig.send()
        done = await rig.done(result["turn_id"])
        assert (done["outcome"], done["reason"]) == ("failed", "timeout")
        assert fake.closed.wait(1.0)

    async def test_ollama_down(self, tmp_path) -> None:
        # Nothing listens on this port: refused at once, well inside 5 s.
        rig = await Rig(tmp_path, None, url="http://127.0.0.1:9").start(wait_ready=False)
        try:
            t0 = time.monotonic()
            result = await rig.send()
            done = await rig.done(result["turn_id"], timeout=6.0)
            assert time.monotonic() - t0 < 5.5
            assert (done["outcome"], done["reason"]) == ("failed", "llm_unavailable")
            status = await rig.ok("chat.status")
            assert status["llm"] == {"model": "qwen3:1.7b", "ready": False,
                                     "error": "llm_unavailable"}
            llm = await rig.ok("llm.status")
            assert llm["loaded"] is False and llm["error"] == "llm_unavailable"
        finally:
            await rig.stop()

    async def test_storage_full(self, rig, monkeypatch) -> None:
        import rsc_host.chat.service as service

        monkeypatch.setattr(service, "free_mb", lambda _d: 150)
        ack = await rig.cmd("chat.send", text="hi")
        assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE
        assert "Storage full" in (ack.message or "")
        status = await rig.ok("chat.status")
        assert status["storage_ok"] is False and status["free_mb"] == 150
        assert rig.chat.robot.state == "idle"
        assert not rig.of("chat.turn")


class TestUnavailable:
    async def test_no_state_folder(self, tmp_path) -> None:
        store = StateStore("/proc/rsc-host-test-not-writable")
        assert not store.available
        rig = await Rig(tmp_path, None, state=store, startup_count=None).start(wait_ready=False)
        try:
            status = await rig.ok("chat.status")
            assert status["available"] is False
            assert "no writable state folder" in status["reason"]
            for verb, args in (("chat.send", {"text": "hi"}), ("chat.list", {}),
                               ("chat.get", {"id": "x"}), ("chat.delete", {"id": "x"})):
                ack = await rig.cmd(verb, **args)
                assert ack.code == ErrorCode.PERIPHERAL_UNAVAILABLE, verb
            assert rig.chat.robot.state == "idle"
        finally:
            await rig.stop()


# ---- reading chats ----


class TestRead:
    async def test_get_during_turn(self, rig, fake) -> None:
        fake.answer = "One is here. Two is here. Three is here. Four is here.\n"
        fake.chunk_delay = 0.08
        result = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"))
        page = await rig.ok("chat.get", id=result["conversation_id"])
        streaming = page["streaming"]
        assert streaming["turn_id"] == result["turn_id"]
        n = streaming["next_index"]
        await rig.until(lambda: len(rig.of("chat.delta")) >= n)
        so_far = "".join(d["text"] for d in rig.of("chat.delta")[:n])
        answer = page["messages"][-1]
        assert (answer["role"], answer["status"]) == ("assistant", "streaming")
        assert answer["text"] == so_far
        await rig.done(result["turn_id"])
        page = await rig.ok("chat.get", id=result["conversation_id"])
        assert page["streaming"] is None
        assert page["messages"][-1]["status"] == "done"

    async def test_list_and_pages(self, rig) -> None:
        ids = []
        for n in range(3):
            r = await rig.send(f"Question {n}?")
            await rig.done(r["turn_id"])
            ids.append(r["conversation_id"])
        r = await rig.send("Again?", conversation_id=ids[0])
        await rig.done(r["turn_id"])
        listing = await rig.ok("chat.list")
        # Newest first by last message: ids[0] has the newest turn.
        assert [c["id"] for c in listing["chats"]] == [ids[0], ids[2], ids[1]]
        assert listing["active_id"] == ids[0]
        first = listing["chats"][0]
        assert first["messages"] == 4 and first["title"] == "Question 0?"
        assert set(first) == {"id", "title", "created_at", "last_at", "messages"}

        page = await rig.ok("chat.get", id=ids[0], limit=3)
        assert [m["role"] for m in page["messages"]] == ["assistant", "user", "assistant"]
        assert page["more"] is True
        older = await rig.ok("chat.get", id=ids[0], before=page["messages"][0]["id"])
        assert [m["text"] for m in older["messages"]] == ["Question 0?"]
        assert older["more"] is False
        assert (await rig.cmd("chat.get", id="nope")).code == ErrorCode.INVALID_ARGS
        assert (await rig.cmd("chat.get", id=ids[0], limit=201)).code == ErrorCode.INVALID_ARGS


# ---- deleting ----


class TestDelete:
    async def test_delete_running_chat_stops_first(self, rig, fake) -> None:
        fake.mode = "stall"
        result = await rig.send()
        await _wait_for_request(fake)
        assert await rig.ok("chat.delete", id=result["conversation_id"]) == {
            "id": result["conversation_id"]
        }
        done = await rig.done(result["turn_id"])
        assert (done["outcome"], done["reason"]) == ("stopped", "deleted")
        await rig.until(lambda: rig.of("chat.updated")[-1].get("deleted"))
        assert rig.of("chat.active")[-1] == {"conversation_id": None}
        assert rig.of("chat.updated")[-1] == {
            "conversation_id": result["conversation_id"], "deleted": True
        }
        assert (await rig.ok("chat.list"))["chats"] == []
        assert (await rig.ok("chat.status"))["active_id"] is None
        assert (await rig.cmd("chat.delete", id="nope")).code == ErrorCode.INVALID_ARGS

    async def test_delete_other_chat_keeps_current(self, rig) -> None:
        a = await rig.send("One?")
        await rig.done(a["turn_id"])
        b = await rig.send("Two?")
        await rig.done(b["turn_id"])
        await rig.ok("chat.delete", id=a["conversation_id"])
        assert rig.chat.active_id == b["conversation_id"]

    async def test_delete_all_really_deletes(self, rig, fake) -> None:
        secret = "zebra-quokka-4711"
        fake.answer = f"The secret word is {secret}. Keep it."
        for _ in range(2):
            r = await rig.send(f"Remember {secret} for me?")
            await rig.done(r["turn_id"])
        assert (await rig.cmd("chat.delete_all")).code == ErrorCode.INVALID_ARGS
        assert (await rig.cmd("chat.delete_all", confirm=False)).code == ErrorCode.INVALID_ARGS
        assert await rig.ok("chat.delete_all", confirm=True) == {"deleted": 2}
        await rig.until(lambda: rig.of("chat.updated")[-1].get("deleted"))
        assert rig.of("chat.updated")[-1] == {"deleted": True}
        assert rig.of("chat.active")[-1] == {"conversation_id": None}

        db = rig.directory / "chats.db"
        conn = sqlite3.connect(db)
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        conn.close()
        for path in rig.directory.glob("chats.db*"):
            assert secret.encode() not in path.read_bytes(), path.name

    async def test_delete_without_foreign_keys_would_leave_messages(self, tmp_path) -> None:
        """Why foreign_keys=ON matters (REVIEW-2 CH4), checked on the schema."""
        from rsc_host.chat.store import _SCHEMA

        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA)
        conn.execute("INSERT INTO conversations VALUES ('c', 't', 0, 0, 'default')")
        conn.execute("INSERT INTO messages (conversation_id, turn_id, role, text, source,"
                     " status, created_at) VALUES ('c', 't', 'user', 'x', 'console', 'done', 0)")
        conn.execute("DELETE FROM conversations")
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1


# ---- the database file ----


class TestDatabase:
    async def test_damaged_file_renamed(self, tmp_path, fake) -> None:
        (tmp_path / "chats.db").write_bytes(b"this is not a database" * 100)
        rig = await Rig(tmp_path, fake).start()
        try:
            assert (tmp_path / "chats.db.damaged-startup-0007").exists()
            assert (await rig.ok("chat.status"))["available"] is True
            r = await rig.send()
            assert (await rig.done(r["turn_id"]))["outcome"] == "done"
        finally:
            await rig.stop()

    async def test_streaming_rows_stopped_at_start(self, tmp_path, fake) -> None:
        rig = await Rig(tmp_path, fake).start()
        fake.mode = "stall_after"
        r = await rig.send()
        await rig.until(lambda: rig.of("chat.delta"))
        # A "crash": the file is left with the answer still streaming.
        conn = sqlite3.connect(tmp_path / "chats.db")
        assert conn.execute("SELECT status FROM messages WHERE role='assistant'").fetchone() == (
            "streaming",)
        conn.close()
        await rig.ok("chat.stop")
        await rig.done(r["turn_id"])
        conn = sqlite3.connect(tmp_path / "chats.db")
        conn.execute("UPDATE messages SET status='streaming', reason=NULL WHERE role='assistant'")
        conn.commit()
        conn.close()
        await rig.stop()

        fake.mode = "normal"
        again = await Rig(tmp_path, fake, startup_count=8).start()
        try:
            page = await again.ok("chat.get", id=r["conversation_id"])
            last = page["messages"][-1]
            assert (last["status"], last["reason"]) == ("stopped", "restart")
            assert again.chat.store.stopped_at_start == 1
            # The current chat isn't kept across a start.
            assert (await again.ok("chat.status"))["active_id"] is None
        finally:
            await again.stop()

    async def test_pragmas(self, rig) -> None:
        def _check() -> tuple:
            c = rig.chat.store.conn
            return tuple(c.execute(f"PRAGMA {p}").fetchone()[0] for p in (
                "journal_mode", "synchronous", "foreign_keys", "secure_delete", "user_version"))
        loop = asyncio.get_running_loop()
        values = await loop.run_in_executor(rig.chat.store._executor, _check)
        assert values == ("wal", 1, 1, 1, 2)  # user_version 2: files (step 4)


# ---- the event loop ----


class TestLoop:
    async def test_slow_store_doesnt_block_loop(self, rig, fake) -> None:
        await rig.ok("research.set", measure=True)
        rig.chat.store.slow_s = 0.08
        fake.answer = THREE
        result = await rig.send()
        await rig.done(result["turn_id"], timeout=10)
        end = [x for x in await rig.log_lines() if x["event"] == "turn_end"][0]
        assert end["data"]["worst_lag_ms"] < 50

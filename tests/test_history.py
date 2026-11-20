"""The history window (C3, S3-26) and the unnamed question (D4, D4a, C11)."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator

import pytest

from rsc_host.chat.history import (
    MAX_TOKENS,
    MAX_TURNS,
    NEW_CHAT_AFTER_S,
    build_messages,
    estimate_tokens,
    target_for_unnamed_question,
    window,
    window_start,
)
from rsc_host.chat.store import Turn
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama


def _turns(n: int, size: int = 30) -> list[Turn]:
    return [Turn(f"Q{i} " + "q" * size, f"A{i} " + "a" * size) for i in range(n)]


def _tokens(turns: list[Turn]) -> float:
    return sum(estimate_tokens(t.question) + estimate_tokens(t.answer) for t in turns)


class TestWindow:
    @pytest.mark.parametrize("size", [10, 100, 300, 700])
    def test_never_over_the_limits(self, size) -> None:
        turns = _turns(30, size)
        for n in range(len(turns) + 1):
            w = window(turns[:n])
            assert len(w) <= MAX_TURNS
            assert _tokens(w) <= MAX_TOKENS

    def test_drops_the_oldest_half_at_once(self) -> None:
        turns = _turns(12)
        starts = [window_start(turns[:n]) for n in range(1, 13)]
        # Grows to 4, then the fifth turn drops the oldest 3 (half of 5,
        # rounded up), leaving 2; then grows again.
        sizes = [n - s for n, s in zip(range(1, 13), starts, strict=False)]
        assert sizes[:5] == [1, 2, 3, 4, 2]
        assert max(sizes) == MAX_TURNS
        # The start only ever moves forward.
        assert starts == sorted(starts)

    def test_drop_by_tokens(self) -> None:
        turns = _turns(4, 500)  # ~334 tokens a turn: two fit, three don't
        assert len(window(turns[:2])) == 2
        assert len(window(turns[:3])) == 1

    def test_one_turn_too_big_for_the_window(self) -> None:
        turns = [Turn("q" * 2000, "a" * 600)]
        assert window(turns) == []

    def test_prefix_byte_identical_between_drops(self) -> None:
        turns = _turns(12)
        previous = None
        for n in range(12):
            msgs = build_messages("System.", turns[:n], f"Question {n}")
            if previous is not None and window_start(turns[:n]) == window_start(turns[: n - 1]):
                # Same start: the earlier prompt, minus its question, is the
                # beginning of this one, byte for byte.
                before = json.dumps(previous[:-1])
                assert json.dumps(msgs[: len(previous) - 1]) == before
            previous = msgs
            assert msgs[0] == {"role": "system", "content": "System."}
            assert msgs[-1] == {"role": "user", "content": f"Question {n}"}


class TestUnnamedQuestion:
    def test_same_chat_within_an_hour(self) -> None:
        assert target_for_unnamed_question("c1", 100.0, 100.0 + NEW_CHAT_AFTER_S - 1) == "c1"

    def test_new_chat_after_an_hour(self) -> None:
        assert target_for_unnamed_question("c1", 100.0, 100.0 + NEW_CHAT_AFTER_S + 1) is None

    def test_new_chat_after_a_restart(self) -> None:
        # Nothing is kept across a start: no current chat, no last turn time.
        assert target_for_unnamed_question(None, None, 5.0) is None
        assert target_for_unnamed_question("c1", None, 5.0) is None


# ---- through the service and the fake ----


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake) -> AsyncIterator[Rig]:
    r = await Rig(tmp_path, fake).start()
    yield r
    await r.stop()


class TestPrompts:
    async def test_prompt_prefix_stays_identical(self, rig, fake) -> None:
        chat_id = None
        for n in range(7):
            fake.answer = f"Answer number {n}. Fine."
            args = {"conversation_id": chat_id} if chat_id else {}
            r = await rig.send(f"Question number {n}?", **args)
            chat_id = r["conversation_id"]
            await rig.done(r["turn_id"])
        requests = [r["messages"] for r in fake.chat_requests()]
        assert [len(m) for m in requests] == [2, 4, 6, 8, 10, 6, 8]  # 0-4 turns, drop, grow
        for a, b in zip(requests, requests[1:], strict=False):
            assert len(b) <= 2 + 2 * MAX_TURNS
            if len(b) == len(a) + 2:
                assert json.dumps(b[: len(a) - 1]) == json.dumps(a[:-1])

    async def test_only_finished_turns_count(self, rig, fake) -> None:
        fake.mode = "404"
        r = await rig.send("Failed one?")
        await rig.done(r["turn_id"])
        fake.mode = "normal"
        r2 = await rig.send("Second?", conversation_id=r["conversation_id"])
        await rig.done(r2["turn_id"])
        assert [m["content"] for m in fake.chat_requests()[-1]["messages"][1:]] == ["Second?"]

    async def test_unnamed_question_target(self, rig) -> None:
        assert rig.chat.target_for_unnamed_question() is None  # after a start
        r = await rig.send()
        await rig.done(r["turn_id"])
        assert rig.chat.target_for_unnamed_question() == r["conversation_id"]
        rig.chat.last_turn_end -= NEW_CHAT_AFTER_S + 1
        assert rig.chat.target_for_unnamed_question() is None

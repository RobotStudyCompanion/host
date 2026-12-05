"""The Ollama client's pieces that need no server, and the fake's modes."""
from __future__ import annotations

import asyncio

import pytest

from rsc_host.chat.llm import LlmClient, ThinkFilter, request_body
from tests.fake_ollama import FakeOllama, pieces


class TestThinkFilter:
    @pytest.mark.parametrize("raw,want", [
        ("Hello there.", "Hello there."),
        ("<think>\n\n</think>\n\nHello.", "Hello."),
        ("<think>plan</think>Hi. <think>more</think>Bye.", "Hi. Bye."),
        ("<think>never closed", ""),
        ("a < b, and <th is not a tag", "a < b, and <th is not a tag"),
    ])
    def test_split_anywhere(self, raw, want) -> None:
        # Fed one character at a time, the shown text only ever grows and ends
        # up the same as when fed at once.
        f = ThinkFilter()
        shown = "".join(f.feed(ch) for ch in raw)
        assert shown + f.visible(final=True)[len(shown):] == want
        once = ThinkFilter()
        once.feed(raw)
        assert once.visible(final=True) == want


def test_request_body_is_fixed() -> None:
    body = request_body("m", [{"role": "user", "content": "hi"}])
    assert body == {
        "model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True,
        "think": False, "keep_alive": -1, "options": {"num_ctx": 2048, "num_predict": 200},
    }


def test_pieces_join_back() -> None:
    text = "One two.  Three\nfour. "
    assert "".join(pieces(text)) == text


async def test_stream_cut_mid_stream_is_eof_without_done() -> None:
    with FakeOllama() as fake:
        fake.mode = "cut"
        stream = LlmClient(fake.url, "m").chat([{"role": "user", "content": "hi"}])
        items = []
        while True:
            item = await asyncio.wait_for(stream.get(), 3)
            items.append(item)
            if item[0] != "line":
                break
        assert items[-1] == ("eof", None)
        assert not any(v.get("done") for k, v in items if k == "line")


async def test_status_queries() -> None:
    with FakeOllama() as fake:
        client = LlmClient(fake.url, "qwen3:1.7b")
        assert await client.loaded() is False
        stream = client.chat([])
        while (await asyncio.wait_for(stream.get(), 3))[0] == "line":
            pass
        assert await client.loaded() is True
        assert await client.version() == "0.0.0-fake"
        assert await client.digest() == "f" * 64

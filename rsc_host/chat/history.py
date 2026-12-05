"""What the model reads, and which chat a question that names none goes to.

**The history window (C3, S3-26).** Ollama reuses its work only for an exact
common prefix of the previous prompt; a miss means reading the whole prompt
again, which on the Pi can take minutes (REVIEW-2 CH7). So the window is small
and fixed (at most :data:`MAX_TURNS` earlier turns and about
:data:`MAX_TOKENS` tokens), and when either is exceeded the **oldest half is
dropped at once**. The turns after that only add to the end, so the prompt's
beginning stays byte-identical from one turn to the next until the next drop.

The window is worked out from the chat's whole list of finished turns, from its
first turn on, so it is the same whenever it is computed (after a restart too)
and needs no saved state.

**The unnamed question (D4, D4a, C11).** Only the robot's button asks a
question that names no chat (step 6). It continues the robot's current chat,
unless the last turn ended more than an hour ago, or the daemon restarted since
(the Pi has no battery-backed clock, so the hour can't be measured across a
restart). The time of the last turn's end is ``time.monotonic()``, kept in
memory only.
"""
from __future__ import annotations

from collections.abc import Sequence

from rsc_host.chat.store import Turn

MAX_TURNS = 4
MAX_TOKENS = 800
CHARS_PER_TOKEN = 3
#: D4: after this long without a turn, an unnamed question starts a new chat.
NEW_CHAT_AFTER_S = 3600.0


def estimate_tokens(text: str) -> float:
    """Characters ÷ 3: no tokenizer on the robot (REVIEW-2 CH7)."""
    return len(text) / CHARS_PER_TOKEN


def _tokens(turns: Sequence[Turn]) -> float:
    return sum(estimate_tokens(t.question) + estimate_tokens(t.answer) for t in turns)


def _fits(turns: Sequence[Turn]) -> bool:
    return len(turns) <= MAX_TURNS and _tokens(turns) <= MAX_TOKENS


def window_start(turns: Sequence[Turn]) -> int:
    """Index of the first turn in the window over ``turns``.

    Replays the chat turn by turn: each turn is added at the end, and whenever
    the window no longer fits, its oldest half (rounded up) is dropped.
    """
    start = 0
    for end in range(1, len(turns) + 1):
        while not _fits(turns[start:end]):
            start += (end - start + 1) // 2
    return start


def window(turns: Sequence[Turn]) -> list[Turn]:
    return list(turns[window_start(turns):])


def build_messages(
    system_prompt: str, turns: Sequence[Turn], question: str
) -> list[dict[str, str]]:
    """The ``messages`` for Ollama: system prompt, the window, the question."""
    messages = [{"role": "system", "content": system_prompt}]
    for turn in window(turns):
        messages.append({"role": "user", "content": turn.question})
        messages.append({"role": "assistant", "content": turn.answer})
    messages.append({"role": "user", "content": question})
    return messages


def target_for_unnamed_question(
    active_id: str | None,
    last_turn_end: float | None,
    now: float,
    *,
    limit_s: float = NEW_CHAT_AFTER_S,
) -> str | None:
    """The chat an unnamed question goes to, or None for a new chat.

    ``last_turn_end`` and ``now`` are ``time.monotonic()`` values. Both None
    after a restart, since neither the current chat nor the time is kept, so
    the first unnamed question then starts a new chat (C11). Not called by any
    verb in step 3; step 6's button calls it.
    """
    if active_id is None or last_turn_end is None:
        return None
    if now - last_turn_end > limit_s:
        return None
    return active_id

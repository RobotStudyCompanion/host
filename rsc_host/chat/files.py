"""Files in chats (step 4): the rules, with no I/O.

**Limits.** At most :data:`MAX_FILE_BYTES` per file (F1, like ``/audio/out``),
:data:`MAX_FILES_PER_QUESTION` per question (FB3). A file uploaded but never
named in ``chat.send`` is deleted after :data:`UNSENT_TTL_S` and at every
start (FB1).

**What the model reads (D14, FA1, FA3).** Only a *readable* file: its name ends
in ``.txt`` or ``.md`` (any case) and its content is valid UTF-8; a leading
UTF-8 byte-order mark is dropped (Kevin, 21 Nov). The files of one question
share :data:`READ_CHARS` characters, in the order ``chat.send`` named them:
each takes what it has until they run out (Kevin, 21 Nov). The split is worked
out once, at send, and stored as each file's ``read_chars``, so the pinned text
is the same in every later turn.

**The pin (FA2, FA2a-d).** The readable, undeleted files of the newest question
that has any are one ``user`` message right under the system prompt (Kevin,
21 Nov: not ``system``, so a student's file carries no system-prompt
authority)::

    The student shared notes.md (first 1,500 of 9,200 characters):
    <the first 1,500 characters>

or ``The student shared notes.md:`` when it was read whole, one block per
file, a blank line between. The cut never depends on the question's length:
with the history window at 800 tokens minus this message (FA2b), the prompt is
never longer than step 3's longest (Kevin, 21 Nov).
"""
from __future__ import annotations

import codecs
import re
from collections.abc import Sequence
from dataclasses import dataclass

#: F1: the same cap as ``/audio/out``.
MAX_FILE_BYTES = 20 * 1024 * 1024
#: FB3.
MAX_FILES_PER_QUESTION = 5
#: FA1: what the model reads of one question's files, together. One constant,
#: to be checked once the Pi's prompt-reading speed is measured (FA1-check).
READ_CHARS = 1500
#: FB1: an unsent file lives this long.
UNSENT_TTL_S = 3600.0
#: Header limits (Kevin, 21 Nov).
MAX_NAME_CHARS = 255
MAX_MIME_CHARS = 255
DEFAULT_MIME = "application/octet-stream"

_READABLE_SUFFIXES = (".txt", ".md")
_BOM = codecs.BOM_UTF8
_BAD_NAME_CHARS = re.compile(r"[/\\\x00-\x1f\x7f]")


def name_problem(name: object) -> str | None:
    """Why ``name`` can't be a file name, or None when it can."""
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME_CHARS:
        return f"name must be 1-{MAX_NAME_CHARS} characters"
    if _BAD_NAME_CHARS.search(name):
        return "name must not contain '/', '\\' or control characters"
    if name in (".", ".."):
        return "name must not be '.' or '..'"
    return None


def readable_name(name: str) -> bool:
    return name.lower().endswith(_READABLE_SUFFIXES)


def examine(name: str, data: bytes) -> tuple[bool, int]:
    """``(readable, chars)``: FA3, and the characters the model could read."""
    if not readable_name(name):
        return False, 0
    if data.startswith(_BOM):
        data = data[len(_BOM):]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False, 0
    return True, len(text)


def share(chars: Sequence[int], cap: int = READ_CHARS) -> list[int]:
    """Each file's ``read_chars``, in order, until ``cap`` runs out."""
    out: list[int] = []
    left = cap
    for n in chars:
        take = min(n, left)
        out.append(take)
        left -= take
    return out


def head_bytes(read_chars: int) -> int:
    """Enough bytes for ``read_chars`` characters of UTF-8, with a BOM."""
    return read_chars * 4 + len(_BOM)


def head_text(data: bytes, read_chars: int) -> str:
    """The first ``read_chars`` characters of ``data``, a prefix of a file
    that was valid UTF-8 (so only its last character can be cut in two)."""
    if data.startswith(_BOM):
        data = data[len(_BOM):]
    text = codecs.getincrementaldecoder("utf-8")("strict").decode(data, final=False)
    return text[:read_chars]


@dataclass(frozen=True)
class PinnedFile:
    id: str
    name: str
    chars: int        # all the file's characters
    read_chars: int   # what the model reads (> 0)
    text: str = ""    # those characters; filled only when building a prompt


def pin_message(files: Sequence[PinnedFile]) -> str | None:
    """The pinned files as one message's text, or None without any."""
    if not files:
        return None
    blocks = []
    for f in files:
        if f.read_chars < f.chars:
            head = (
                f"The student shared {f.name}"
                f" (first {f.read_chars:,} of {f.chars:,} characters):"
            )
        else:
            head = f"The student shared {f.name}:"
        blocks.append(f"{head}\n{f.text}")
    return "\n\n".join(blocks)


def pinned_summary(files: Sequence[PinnedFile]) -> dict[str, object] | None:
    """``pinned`` in ``chat.status`` and ``chat.get`` (FA2d)."""
    if not files:
        return None
    return {
        "file_ids": [f.id for f in files],
        "read_chars": sum(f.read_chars for f in files),
        "total_chars": sum(f.chars for f in files),
    }

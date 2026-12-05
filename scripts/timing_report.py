#!/usr/bin/env python3
"""Per-turn timings from rsc-host's research log (L5).

Run on a laptop against log files copied off the robot (``scp``)::

    python3 timing_report.py startup-0007-01.jsonl startup-0007-02.jsonl
    python3 timing_report.py logs/            # every *.jsonl in a folder
    python3 timing_report.py --csv logs/ > turns.csv

Standard library only. One row per turn, in log order:

==============  ==============================================================
startup         ``startup_count`` of the run the turn belongs to
turn            first 8 characters of the turn id (the key into the chat
                database, which holds the text; the log never does)
participant     the code when the turn started, or "—"
source          ``console`` (``voice``, ``routine`` later)
waiting         the waiting condition (on/off) when the turn started
submit→1st      seconds from submit to the first token. Submit is the question
                reaching the host; for a spoken one, the user's last sound
1st→end         seconds from the first token to the end of generation
tok/s ollama    ``eval_count / eval_duration`` from Ollama's last line
tok/s host      the host's own count of pieces over its own stream time, which
                also exists for stopped and failed answers
prompt tok      ``prompt_eval_count``: tokens Ollama read (CH7: check on the
                robot whether this is the whole prompt or only the new part)
prompt s        ``prompt_eval_duration``: seconds reading the prompt
load s          ``load_duration``: seconds loading the model
submit→end      seconds from submit to the end of the turn (after the robot's last
                sound, when the answer is spoken)
outcome         done / stopped / failed
reason          why it stopped or failed, or "—"; "(capped)" when truncated
lag ms          worst event-loop lag during the turn
temp °C         highest CPU temperature sampled during the turn
cpu %           highest CPU use sampled during the turn
throttled       any non-zero ``vcgencmd get_throttled`` value seen, else 0x0
spoken          whether the answer was to be read aloud; if not, why (muted,
                not_requested)
talk→text       seconds from the user's last sound to the text (spoken questions)
text→1st        seconds from the text to the first token (spoken questions)
1st→sound       seconds from the first token to the robot's first sound
sound→last      seconds from the robot's first sound to its last
submit→talked   seconds from submit to the robot's last sound: the total the
                latency whiteboard asks for
stt s           seconds speech to text took
tts s           seconds text to speech took, over all sentences
wait s          seconds the waiting routine ran, from its start to its end
actions         how many of its actions ran
==============  ==============================================================

A turn that was not spoken, or not asked by voice, has "—" in the columns that
don't apply. So has a turn without the waiting routine, in its two columns. A
spoken answer that failed or was stopped before its first sound has no sound
columns.

The welcome's question (``onboarding: true`` on its ``turn_start``) is left out, of
the table and of the CSV. How many were left out is printed on stderr.

Samples come once a second, so a turn shorter than that may fall between two;
"during the turn" therefore includes the sample just before it starts and just
after it ends (up to 1 s either side).

Network time from the console to the robot is not included.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

DASH = "—"
SAMPLE_SLACK_S = 1.0

COLUMNS = [
    "startup", "turn", "participant", "source", "waiting",
    "submit→1st", "1st→end", "tok/s ollama", "tok/s host",
    "prompt tok", "prompt s", "load s", "submit→end",
    "outcome", "reason", "lag ms", "temp °C", "cpu %", "throttled",
    "spoken", "talk→text", "text→1st", "1st→sound", "sound→last", "submit→talked",
    "stt s", "tts s",
    "wait s", "actions",
]

#: A turn's lines, by service and event; the ones with the same event name in
#: two services need both.
_BY_SERVICE = {
    ("listen", "user_speech_end"): "user_speech_end",
    ("stt", "start"): "stt_start",
    ("stt", "end"): "stt_end",
    ("routine", "start"): "routine_start",
    ("routine", "end"): "routine_end",
}
_ONCE = {
    "turn_start", "llm_request", "llm_first_token", "llm_end", "turn_end",
    "robot_speech_start", "robot_speech_end",
}


def _files(paths: Iterable[str]) -> list[Path]:
    out: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            out.extend(sorted(p.glob("*.jsonl")))
        else:
            out.append(p)
    return out


def read_lines(paths: Iterable[str]) -> Iterator[dict[str, Any]]:
    for path in _files(paths):
        with open(path, encoding="utf-8") as fh:
            for number, raw in enumerate(fh, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    line = json.loads(raw)
                except ValueError:
                    print(f"{path}:{number}: not JSON, skipped", file=sys.stderr)
                    continue
                if isinstance(line, dict):
                    yield line


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return DASH
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _ns(value: Any) -> float | None:
    return value / 1e9 if isinstance(value, (int, float)) else None


def _between(a: dict | None, b: dict | None) -> float | None:
    if a is None or b is None:
        return None
    return b["seconds"] - a["seconds"]


def is_welcome(line: dict[str, Any]) -> bool:
    """A ``turn_start`` of the welcome's question."""
    return line.get("event") == "turn_start" and line.get("data", {}).get("onboarding") is True


def build_rows(lines: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    turns: dict[tuple[Any, str], dict[str, dict]] = {}
    order: list[tuple[Any, str]] = []
    samples: dict[Any, list[dict]] = {}
    synth: dict[tuple[Any, str], list[Any]] = {}
    for line in lines:
        run = line.get("startup_count")
        event = line.get("event")
        if event == "sample":
            samples.setdefault(run, []).append(line)
            continue
        turn = line.get("turn")
        if not turn:
            continue
        event = _BY_SERVICE.get((line.get("service"), event), event)
        if event == "sentence":
            synth.setdefault((run, turn), []).append(line.get("data", {}).get("synth_s"))
            continue
        if event not in _ONCE and event not in _BY_SERVICE.values():
            continue
        key = (run, turn)
        if key not in turns:
            turns[key] = {}
            order.append(key)
        turns[key].setdefault(event, line)

    rows = []
    for key in order:
        t = turns[key]
        start, first = t.get("turn_start"), t.get("llm_first_token")
        llm_end, end = t.get("llm_end"), t.get("turn_end")
        if start is None:
            continue  # the log began mid-turn
        if is_welcome(start):
            continue
        submit = t.get("user_speech_end", start)
        text = t.get("stt_end")
        sound, last = t.get("robot_speech_start"), t.get("robot_speech_end")
        made = [s for s in synth.get(key, []) if isinstance(s, (int, float))]
        sd = start.get("data", {})
        ld = (llm_end or {}).get("data", {})
        ed = (end or {}).get("data", {})

        eval_s = _ns(ld.get("eval_duration"))
        ollama_rate = (
            ld["eval_count"] / eval_s
            if eval_s and isinstance(ld.get("eval_count"), (int, float)) else None
        )
        pieces = ld.get("chunks")
        if isinstance(pieces, int) and ld.get("done"):
            pieces -= 1  # Ollama's last line carries no text
        host_s = ld.get("host_stream_s")
        host_rate = pieces / host_s if isinstance(pieces, int) and host_s else None

        reason = ed.get("reason") or DASH
        if ed.get("truncated"):
            reason = "(capped)" if reason == DASH else f"{reason} (capped)"

        lo = start["seconds"] - SAMPLE_SLACK_S
        hi = (end or llm_end or start)["seconds"] + SAMPLE_SLACK_S
        seen = [s.get("data", {}) for s in samples.get(key[0], []) if lo <= s["seconds"] <= hi]
        temps = [s["cpu_temp_c"] for s in seen if s.get("cpu_temp_c") is not None]
        cpus = [s["cpu_percent"] for s in seen if s.get("cpu_percent") is not None]
        flags = [s["throttled"] for s in seen if s.get("throttled") is not None]
        throttled = None
        if flags:
            nonzero = [f for f in flags if f not in ("0x0", "0")]
            throttled = ",".join(sorted(set(nonzero))) if nonzero else "0x0"

        rows.append({
            "startup": _num(key[0]),
            "turn": str(key[1])[:8],
            "participant": start.get("participant") or DASH,
            "source": sd.get("source") or DASH,
            "waiting": _num(sd.get("waiting")),
            "submit→1st": _num(_between(submit, first)),
            "1st→end": _num(_between(first, llm_end) if first else None),
            "tok/s ollama": _num(ollama_rate, 1),
            "tok/s host": _num(host_rate, 1),
            "prompt tok": _num(ld.get("prompt_eval_count")),
            "prompt s": _num(_ns(ld.get("prompt_eval_duration"))),
            "load s": _num(_ns(ld.get("load_duration"))),
            "submit→end": _num(_between(submit, end)),
            "outcome": ed.get("outcome") or DASH,
            "reason": reason,
            "lag ms": _num(ed.get("worst_lag_ms"), 1),
            "temp °C": _num(max(temps) if temps else None, 1),
            "cpu %": _num(max(cpus) if cpus else None, 1),
            "throttled": throttled or DASH,
            "spoken": ed.get("not_spoken") or _num(ed.get("spoken")),
            "talk→text": _num(_between(t.get("user_speech_end"), text)),
            "text→1st": _num(_between(text, first)),
            "1st→sound": _num(_between(first, sound)),
            "sound→last": _num(_between(sound, last)),
            "submit→talked": _num(_between(submit, last) if sound else None),
            "stt s": _num(_between(t.get("stt_start"), text)),
            "tts s": _num(float(sum(made)) if made else None),
            "wait s": _num(_between(t.get("routine_start"), t.get("routine_end"))),
            "actions": _num((t.get("routine_end") or {}).get("data", {}).get("actions")),
        })
    return rows


def print_table(rows: list[dict[str, str]], out: Any = sys.stdout) -> None:
    widths = {c: max([len(c)] + [len(r[c]) for r in rows]) for c in COLUMNS}
    print("  ".join(c.ljust(widths[c]) for c in COLUMNS).rstrip(), file=out)
    for r in rows:
        print("  ".join(r[c].ljust(widths[c]) for c in COLUMNS).rstrip(), file=out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("logs", nargs="+", help="log files, or folders of *.jsonl")
    parser.add_argument("--csv", action="store_true", help="comma-separated, for a spreadsheet")
    args = parser.parse_args(argv)
    lines = list(read_lines(args.logs))
    rows = build_rows(lines)
    left_out = sum(map(is_welcome, lines))
    if args.csv:
        writer = csv.DictWriter(sys.stdout, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    else:
        print_table(rows)
        print(f"\n{len(rows)} turn(s)", file=sys.stderr)
    if left_out:
        print(f"{left_out} welcome question(s) left out", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

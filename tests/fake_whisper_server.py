#!/usr/bin/env python3
"""A stand-in for whisper.cpp's ``whisper-server``: started as a program, with
the arguments the real one gets. Answers every recording with the text in the
file named by ``FAKE_WHISPER_TEXT``; the text ``die`` ends the program instead,
and ``hang`` never answers. Standard library only.
"""
import argparse
import http.server
import json
import os
import time


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with open(os.environ["FAKE_WHISPER_TEXT"], encoding="utf-8") as fh:
            text = fh.read()
        if text == "die":
            os._exit(1)
        if text == "hang":
            time.sleep(60)
        assert self.path == "/inference" and b"RIFF" in body and b"json" in body
        with open(os.environ["FAKE_WHISPER_TEXT"] + ".wav", "wb") as fh:
            fh.write(body[body.index(b"RIFF"):body.rindex(b"\r\n--")])
        answer = json.dumps({"text": text}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args: object) -> None:
        pass


parser = argparse.ArgumentParser()
parser.add_argument("--model")
parser.add_argument("--host")
parser.add_argument("--port", type=int)
parser.add_argument("--language")
parser.add_argument("--threads", type=int)
args = parser.parse_args()
assert args.host == "127.0.0.1" and args.language == "en" and args.threads
with open(os.environ["FAKE_WHISPER_TEXT"] + ".pid", "w") as pid:
    pid.write(str(os.getpid()))
http.server.ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()

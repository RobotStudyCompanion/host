"""The whole daemon (``__main__._run``) with chat, against the fake Ollama.

One test only: ``_run`` registers its verbs on the module-level dispatcher,
which accepts each name once per process.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any

import websockets

from rsc_host.config import ChatSettings, Config, VoiceSettings
from tests.fake_ollama import FakeOllama
from tests.fake_wyoming import FakeStt, FakeTts

TOKEN = "chat-test-token"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Client:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.events: list[dict[str, Any]] = []
        self._acks: dict[str, asyncio.Future] = {}
        self._n = 0
        self._task = asyncio.get_running_loop().create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg["type"] == "ack":
                    fut = self._acks.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                else:
                    self.events.append(msg)
        except websockets.ConnectionClosed:
            pass

    async def cmd(self, verb: str, **args: Any) -> dict[str, Any]:
        self._n += 1
        cid = f"c{self._n}"
        fut = asyncio.get_running_loop().create_future()
        self._acks[cid] = fut
        await self.ws.send(json.dumps({"type": "cmd", "id": cid, "verb": verb, "args": args}))
        return await asyncio.wait_for(fut, 10)

    async def until(self, pred: Any, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not pred():
            assert time.monotonic() < deadline, "condition never became true"
            await asyncio.sleep(0.01)

    def done(self, turn_id: str) -> list[dict[str, Any]]:
        return [e["data"] for e in self.events
                if e["topic"] == "chat.done" and e["data"]["turn_id"] == turn_id]


async def test_daemon_poweroff_and_shutdown_during_turn(tmp_path, monkeypatch) -> None:
    from rsc_host.__main__ import _run

    monkeypatch.setenv("RSC_HOST_STATE_DIR", str(tmp_path))
    port = _free_port()
    with FakeOllama() as fake, FakeStt() as stt, FakeTts() as tts:
        config = Config(
            bind="127.0.0.1", port=port, token=TOKEN, backend="fake",
            tls_cert=None, tls_key=None, log_level="INFO", advertise=False,
            robot_name=None, chat=ChatSettings(ollama_url=fake.url),
            voice=VoiceSettings(stt_uri=stt.uri, tts_uri=tts.uri),
        )
        stop = asyncio.Event()
        daemon = asyncio.get_running_loop().create_task(_run(config, shutdown=stop))
        ws = None
        for _ in range(100):
            try:
                ws = await websockets.connect(
                    f"ws://127.0.0.1:{port}/", subprotocols=["bearer", TOKEN]
                )
                break
            except OSError:
                await asyncio.sleep(0.05)
        assert ws is not None, "the daemon never listened"
        client = _Client(ws)
        try:
            status = (await client.cmd("status"))["result"]
            assert status["startup_count"] == 1
            assert "chat.send" in status["verbs"] and "research.set" in status["verbs"]
            assert (await client.cmd("chat.status"))["result"]["startup_count"] == 1

            # Step 4: _run registers /files/upload and /files/download, behind the token.
            assert "chat.file.delete" in status["verbs"]
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/files/upload", subprotocols=["bearer", TOKEN]
            ) as up:
                await up.send(json.dumps({"name": "a.txt", "mime": "text/plain", "size": 3}))
                await up.send(b"abc")
                uploaded = json.loads(await up.recv())
            assert uploaded["ok"] is True and uploaded["file"]["readable"] is True
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/files/download", subprotocols=["bearer", TOKEN]
            ) as down:
                await down.send(json.dumps({"id": uploaded["file"]["id"]}))
                assert json.loads(await down.recv())["size"] == 3
                assert await down.recv() == b"abc"
            try:
                await websockets.connect(
                    f"ws://127.0.0.1:{port}/files/upload", subprotocols=["bearer", "wrong"]
                )
            except websockets.InvalidStatus as exc:
                assert exc.response.status_code == 401
            else:
                raise AssertionError("a wrong token was let in")

            # Step 6: _run wires the microphone, the guard and the audio stops.
            assert "chat.listen" in status["verbs"] and "chat.listen.stop" in status["verbs"]
            heard = (await client.cmd("chat.listen"))["result"]
            await client.until(lambda: [
                e for e in client.events if e["topic"] == "chat.listening"])
            voice = (await client.cmd("chat.status"))["result"]
            assert (voice["state"], voice["turn_id"]) == ("listening", heard["turn_id"])
            assert voice["voice"]["stt"] == {"ready": True, "name": "fake-stt"}
            ack = await client.cmd("audio.selftest", seconds=0.5)
            assert (ack["code"], ack["message"]) == ("PERIPHERAL_BUSY", "The robot is answering")
            assert (await client.cmd("audio.stop_play"))["ok"] is True
            await client.until(lambda: [
                e for e in client.events if e["topic"] == "chat.listen.done"])
            assert [e["data"] for e in client.events if e["topic"] == "chat.listen.done"] == [
                {"turn_id": heard["turn_id"], "outcome": "cancelled"}]

            # robot.stop_all stops the answer too: _run wires stop_answer.
            fake.mode = "stall"
            zeroth = (await client.cmd("chat.send", text="Zero?"))["result"]
            await client.until(lambda: len(fake.chat_requests()) >= 1)
            ack = await client.cmd("robot.stop_all")
            assert ack["result"] == {"stopped": ["chat"]}
            await client.until(lambda: client.done(zeroth["turn_id"]))
            assert client.done(zeroth["turn_id"])[0]["reason"] == "stopped_by_user"

            # Step 7: _run wires the waiting routine, its lock and Stop all.
            assert "routine.status" in status["verbs"]
            await client.cmd("research.set", waiting=True)
            waited = (await client.cmd("chat.send", text="Wait?"))["result"]
            await client.until(lambda: [
                e for e in client.events if e["topic"] == "routine.started"])
            await client.until(lambda: len(fake.chat_requests()) >= 2)
            assert (await client.cmd("ring.off"))["code"] == "PERIPHERAL_BUSY"
            ack = await client.cmd("robot.stop_all")
            assert ack["result"] == {"stopped": ["routine", "chat"]}
            await client.until(lambda: client.done(waited["turn_id"]))
            assert (await client.cmd("ring.off"))["ok"] is True
            await client.cmd("research.set", waiting=False)

            # Step 8: _run wires the welcome, its lock, Stop all and the close.
            assert "routine.run" in status["verbs"] and "routine.skip" in status["verbs"]

            def welcomes() -> list[dict[str, Any]]:
                return [e["data"] for e in client.events if e["topic"] == "routine.done"
                        and e["data"]["routine"] == "onboarding"]

            ack = await client.cmd("routine.run", routine="onboarding")
            assert ack["ok"] is True, ack
            assert (await client.cmd("chat.status"))["result"]["state"] == "welcome"
            assert (await client.cmd("ring.off"))["code"] == "PERIPHERAL_BUSY"
            ack = await client.cmd("robot.stop_all")
            assert "routine" in ack["result"]["stopped"]
            await client.until(lambda: len(welcomes()) == 1)
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/", subprotocols=["bearer", TOKEN]
            ) as starter:
                other = _Client(starter)
                ack = await other.cmd("routine.run", routine="onboarding")
                assert ack["ok"] is True, ack
            await client.until(lambda: len(welcomes()) == 2)
            assert [w["outcome"] for w in welcomes()] == ["cancelled", "cancelled"]
            await client.until(lambda: [
                e["data"]["state"] for e in client.events if e["topic"] == "robot.state"
            ][-1] == "idle")

            # A power-off that goes ahead stops the answer, reason restart.
            first = (await client.cmd("chat.send", text="One?"))["result"]
            await client.until(lambda: len(fake.chat_requests()) >= 3)
            ack = await client.cmd("system.poweroff", confirm=True, delay_s=0)
            assert ack["result"]["scheduled"] is True
            await client.until(lambda: client.done(first["turn_id"]))
            done = client.done(first["turn_id"])[0]
            assert (done["outcome"], done["reason"]) == ("stopped", "restart")

            # Shutdown while Ollama sends nothing: _run returns within 2 s.
            fake.closed.clear()
            second = (await client.cmd("chat.send", text="Two?"))["result"]
            await client.until(lambda: len(fake.chat_requests()) >= 4)
            t0 = time.monotonic()
            stop.set()
            await asyncio.wait_for(daemon, 2.0)
            assert time.monotonic() - t0 < 2.0
            assert fake.closed.wait(1.0)
            await client.until(lambda: client.done(second["turn_id"]), 1.0)
            assert client.done(second["turn_id"])[0]["reason"] == "restart"
        finally:
            if not daemon.done():
                stop.set()
                await asyncio.wait_for(daemon, 5.0)
            await ws.close()
            client._task.cancel()

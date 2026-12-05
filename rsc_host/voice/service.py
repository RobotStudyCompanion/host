"""What the two speech services' clients share: a Wyoming connection, and
whether the service is there (DT5).

A service is ``ready`` once it has answered ``describe`` with a program of its
kind. The limits are Kevin's (2 Dec): 5 s to connect, 30 s for an answer.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from wyoming.client import AsyncClient
from wyoming.info import Describe, Info

log = logging.getLogger(__name__)

CONNECT_S = 5.0
ANSWER_S = 30.0


class SpeechServiceError(Exception):
    """The service couldn't be reached, was too slow, or answered an error."""


class SpeechService:
    """One Wyoming service: ``kind`` is ``asr`` or ``tts`` in its ``info``."""

    kind = ""
    reason = ""   # the reason code when it isn't there

    def __init__(self, uri: str) -> None:
        self.uri = uri
        self.ready = False
        self.name: str | None = None
        self.version: str | None = None
        self.error: str | None = None

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ready": self.ready}
        if self.name is not None:
            out["name"] = self.name
        if self.error is not None:
            out["error"] = self.error
        return out

    def facts(self) -> dict[str, Any]:
        """For the research log's header."""
        return {"name": self.name, "version": self.version}

    def failed(self) -> None:
        self.ready, self.error = False, self.reason

    @contextlib.asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncClient]:
        client = AsyncClient.from_uri(self.uri, connect_timeout=CONNECT_S)
        await client.connect()
        try:
            yield client
        finally:
            # Closing a connection the other side already dropped raises.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.disconnect(), 1.0)

    async def describe(self, timeout: float = CONNECT_S) -> bool:
        """Ask the service what it is. Never raises."""
        try:
            async with asyncio.timeout(timeout):
                async with self.connection() as client:
                    await client.write_event(Describe().event())
                    while True:
                        event = await client.read_event()
                        if event is None:
                            raise SpeechServiceError("closed before answering")
                        if Info.is_type(event.type):
                            break
            programs = getattr(Info.from_event(event), self.kind)
            if not programs:
                raise SpeechServiceError(f"no {self.kind} program")
        except Exception as exc:
            if self.ready or self.error is None:
                log.info("%s is not ready: %s %s", self.uri, type(exc).__name__, exc)
            self.failed()
            return False
        if not self.ready:
            log.info("%s is ready: %s %s", self.uri, programs[0].name, programs[0].version)
        self.ready, self.error = True, None
        self.name, self.version = programs[0].name, programs[0].version
        return True

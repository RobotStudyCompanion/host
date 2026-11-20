"""The robot's one state, and the one owner of the arcade button (B1).

Step 3 has two states (S3-22): ``idle``, and ``thinking`` from an accepted
``chat.send`` until its ``chat.done``. Voice (step 6) adds ``listening``,
``transcribing`` and ``speaking``. Busy (C1) means "not idle".

:meth:`RobotState.claim` is synchronous and raises at once when busy, so a
handler that calls it as its first statement can't race another one (the same
rule ``motion.py`` uses). Every change is published as ``robot.state`` and,
while measuring, logged.

This module is the only subscriber to ``button.press`` (S3-23), so one press
can never mean two things to two parts. In step 3 a press does nothing yet: it
is logged with the state it arrived in, while measuring. Step 6 gives it its
jobs (C4's held press, listening).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from rsc_host.errors import PeripheralBusyError
from rsc_host.events import EventBus
from rsc_host.protocol import Event

if TYPE_CHECKING:
    from rsc_host.research import Research, TurnLog

log = logging.getLogger(__name__)

IDLE = "idle"
THINKING = "thinking"
BUSY_MESSAGE = "The robot is answering"


class RobotState:
    def __init__(self, bus: EventBus, research: Research | None = None) -> None:
        self._bus = bus
        self._research = research
        self.state = IDLE
        self.turn_id: str | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def busy(self) -> bool:
        return self.state != IDLE

    def claim(self, turn_id: str) -> None:
        """Take the robot for a turn, or raise ``PeripheralBusyError``.

        Synchronous on purpose: nothing can run between the check and the set.
        Publishes nothing; :meth:`announce` does, once the turn is accepted.
        """
        if self.state != IDLE:
            raise PeripheralBusyError(BUSY_MESSAGE)
        self.state = THINKING
        self.turn_id = turn_id

    def set_idle(self) -> None:
        """Back to idle without publishing: a claim the send gave back before
        announcing it, or the moment a turn ends, just before its ``chat.done``
        (so a console reacting to ``chat.done`` finds the robot free)."""
        self.state = IDLE
        self.turn_id = None

    async def announce(self, tlog: TurnLog | None = None) -> None:
        """Publish (and log) the current state."""
        await self._changed(tlog)

    async def release(self, tlog: TurnLog | None = None) -> None:
        self.state = IDLE
        self.turn_id = None
        await self._changed(tlog)

    async def _changed(self, tlog: TurnLog | None) -> None:
        data: dict[str, Any] = {"state": self.state}
        if self.turn_id is not None:
            data["turn_id"] = self.turn_id
        line = {"state": self.state}
        if tlog is not None:
            tlog.line("robot", "state", line)
        elif self._research is not None:
            self._research.log("robot", "state", turn=self.turn_id, data=line)
        await self._bus.publish(Event(topic="robot.state", source="host", data=data))

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "turn_id": self.turn_id}

    # ---- the button ----

    async def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._watch_button())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _watch_button(self) -> None:
        async with self._bus.subscribe() as queue:
            while True:
                event = await queue.get()
                if event.topic != "button.press" or event.source != "host":
                    continue
                try:
                    self.on_press(event.data or {})
                except Exception:
                    log.exception("button press handling failed")

    def on_press(self, data: dict[str, Any]) -> None:
        """Step 3: log the press and the state it arrived in; nothing else."""
        if self._research is not None:
            self._research.log(
                "robot", "button", turn=self.turn_id,
                data={"state": self.state, "pin": data.get("pin")},
            )

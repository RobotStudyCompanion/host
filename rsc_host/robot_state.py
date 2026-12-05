"""The robot's one state, and the one owner of the arcade button (B1).

``idle``, ``listening``, ``transcribing``, ``thinking``, ``speaking`` (V20) and
``welcome`` (step 8: the robot talks in its welcome; there is no turn). A typed
question goes ``idle`` to ``thinking``; a spoken one starts with ``listening``.
``speaking`` runs from the first sound to the last (V15). Busy (C1) means "not
idle".

:meth:`RobotState.claim` is synchronous and raises at once when busy, so a
handler that calls it as its first statement can't race another one (the same
rule ``motion.py`` uses). Every change is published as ``robot.state`` and,
while measuring, logged.

**The button (V6).** This module is the only subscriber to ``button.press`` and
``button.release``, so one press can never mean two things to two parts. What a
press means is fixed by the state it arrived in:

* ``idle``: listen, at once.
* ``listening``: short ends the question, held cancels it.
* otherwise: short is ignored with the busy cue, held stops the answer, or in
  ``welcome`` cancels the welcome.

A held press acts after :data:`HOLD_S`, with the finger still down; a short one
acts at the release (Kevin, 2 Dec).

**The button light (V10).** On while listening, and three blinks as a cue. The
light's own mode is back afterwards (DT6).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from rsc_host.errors import PeripheralBusyError, PeripheralUnavailableError
from rsc_host.events import EventBus
from rsc_host.peripherals.audio import BUSY_MESSAGE
from rsc_host.protocol import Event

if TYPE_CHECKING:
    from rsc_host.peripherals.button_led import ButtonLed
    from rsc_host.research import Research, TurnLog

log = logging.getLogger(__name__)

IDLE = "idle"
LISTENING = "listening"
TRANSCRIBING = "transcribing"
THINKING = "thinking"
SPEAKING = "speaking"
WELCOME = "welcome"

#: The states in which the voice turn owns the speaker and microphone (V9).
VOICE_STATES = frozenset({LISTENING, TRANSCRIBING, SPEAKING})

#: The busy message while the robot gives its welcome (S8-15).
WELCOME_MESSAGE = "The robot is welcoming a new user"

HOLD_S = 1.0  # V6a


class ButtonActions(Protocol):
    """What a press can do. Chat implements it."""

    async def button_listen(self) -> None: ...
    async def button_end(self, turn_id: str | None) -> None: ...
    async def button_stop(self, turn_id: str | None) -> None: ...


@dataclass
class _Press:
    state: str
    turn_id: str | None
    timer: asyncio.TimerHandle | None = None


class RobotState:
    def __init__(self, bus: EventBus, research: Research | None = None) -> None:
        self._bus = bus
        self._research = research
        self.state = IDLE
        self.turn_id: str | None = None
        #: Set once chat has started; without them a press is only logged.
        self.actions: ButtonActions | None = None
        self.light: ButtonLed | None = None
        self._task: asyncio.Task[None] | None = None
        self._press: _Press | None = None
        self._pending: set[asyncio.Task[None]] = set()

    @property
    def busy(self) -> bool:
        return self.state != IDLE

    def voice_busy(self) -> bool:
        """The voice turn owns the speaker and microphone (V9)."""
        return self.state in VOICE_STATES

    def audio_held(self) -> bool:
        """The audio guard: a voice turn, or the welcome."""
        return self.state in VOICE_STATES or self.state == WELCOME

    def busy_message(self) -> str:
        return WELCOME_MESSAGE if self.state == WELCOME else BUSY_MESSAGE

    def claim(self, turn_id: str | None, state: str = THINKING) -> None:
        """Take the robot for a turn, or raise ``PeripheralBusyError``.

        Synchronous on purpose: nothing can run between the check and the set.
        Publishes nothing; :meth:`announce` does, once the turn is accepted.
        """
        if self.state != IDLE:
            raise PeripheralBusyError(self.busy_message())
        self.state = state
        self.turn_id = turn_id

    def set_state(self, state: str) -> None:
        """Move on within a turn, without publishing."""
        self.state = state

    def set_idle(self) -> None:
        """Back to idle without publishing: a claim the send gave back before
        announcing it, or the moment a turn ends, just before its last event
        (so a console reacting to it finds the robot free)."""
        self.state = IDLE
        self.turn_id = None

    async def announce(self, tlog: TurnLog | None = None) -> None:
        """Publish (and log) the current state."""
        data: dict[str, Any] = {"state": self.state}
        if self.turn_id is not None:
            data["turn_id"] = self.turn_id
        line = {"state": self.state}
        if tlog is not None:
            tlog.line("robot", "state", line)
        elif self._research is not None:
            self._research.log("robot", "state", turn=self.turn_id, data=line)
        await self._show(self.state == LISTENING)
        await self._bus.publish(Event(topic="robot.state", source="host", data=data))

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "turn_id": self.turn_id}

    # ---- the button light ----

    async def _show(self, listening: bool) -> None:
        if self.light is None:
            return
        try:
            if listening:
                await self.light.cue_on()
            elif self._lit:
                await self.light.cue_off()
        except Exception:
            log.exception("button light cue failed")
        self._lit = listening

    _lit = False

    async def blink(self) -> None:
        """Three quick blinks: nothing heard, or busy."""
        if self.light is None:
            return
        try:
            await self.light.cue_blink()
        except Exception:
            log.exception("button light cue failed")

    # ---- the button ----

    async def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._watch_button())

    async def stop(self) -> None:
        self._forget_press()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _watch_button(self) -> None:
        async with self._bus.subscribe() as queue:
            while True:
                event = await queue.get()
                if event.source != "host":
                    continue
                try:
                    if event.topic == "button.press":
                        self.on_press(event.data or {})
                    elif event.topic == "button.release":
                        self.on_release()
                except Exception:
                    log.exception("button handling failed")

    def on_press(self, data: dict[str, Any]) -> None:
        if self._research is not None:
            self._research.log(
                "robot", "button", turn=self.turn_id,
                data={"state": self.state, "pin": data.get("pin")},
            )
        self._forget_press()
        if self.actions is None:
            return
        if self.state == IDLE:
            self._spawn(self._listen())
            return
        press = _Press(self.state, self.turn_id)
        press.timer = asyncio.get_running_loop().call_later(HOLD_S, self._held, press)
        self._press = press

    def on_release(self) -> None:
        press = self._press
        self._forget_press()
        if press is None or self.actions is None:
            return
        if press.state == LISTENING:
            self._spawn(self.actions.button_end(press.turn_id))
        else:
            self._spawn(self.blink())

    def _held(self, press: _Press) -> None:
        self._forget_press()
        if self.actions is not None:
            self._spawn(self.actions.button_stop(press.turn_id))

    async def _listen(self) -> None:
        assert self.actions is not None
        try:
            await self.actions.button_listen()
        except PeripheralBusyError:   # a console was faster
            await self.blink()
        except PeripheralUnavailableError as exc:   # DT5: nothing visible
            log.info("button press: not listening: %s", exc)

    def _forget_press(self) -> None:
        press, self._press = self._press, None
        if press is not None and press.timer is not None:
            press.timer.cancel()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(self._quietly(coro))
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _quietly(self, coro: Coroutine[Any, Any, None]) -> None:
        try:
            await coro
        except Exception:
            log.exception("button action failed")

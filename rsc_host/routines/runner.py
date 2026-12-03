"""Runs one routine at a time, and always cleans up after it.

* :meth:`RoutineRunner.start` starts one. If one is running, the second start is
  skipped and logged.
* :meth:`RoutineRunner.end` says "the answer is here". It returns at once, and
  the routine finishes in the background, so speaking never waits for it.
* :meth:`RoutineRunner.stop` cuts the routine now and waits until it is over.
  :meth:`RoutineRunner.stop_run` does the same for one run, with its own outcome.

The first of these decides the outcome. Later ones change nothing.

A run belongs to a turn (the waiting routine) or to nothing (the welcome), and
then it may belong to a connection.

While a routine runs, its ``locks`` (verbs) are refused as busy (S7-09). They may
change during the run. The dispatcher asks :meth:`RoutineRunner.check` before each
command. The routine itself calls the hardware directly, so it doesn't block
itself.

The end of a run is always the same, and each step is tried even if another one
fails: stop what moves, the cue (only when it is ``done``), put everything back,
``routine end`` in the log, controls free, ``routine.done``, the robot free.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from rsc_host.dispatch import Dispatcher
from rsc_host.errors import PeripheralBusyError, PeripheralUnavailableError
from rsc_host.events import EventBus
from rsc_host.motion import Owner, current_owner
from rsc_host.peripherals.audio import BUSY_MESSAGE
from rsc_host.protocol import Event
from rsc_host.research import TurnLog

if TYPE_CHECKING:
    from rsc_host.routines.onboarding import Onboarding

log = logging.getLogger(__name__)

#: How long to wait before cancelling a routine again. Code that waits for its
#: own cancelled task (``Ring._cancel_task``) can swallow a cancel.
_CANCEL_AGAIN_S = 0.05


@dataclass
class Run:
    """One run of one routine."""

    routine: Routine
    turn_id: str | None
    tlog: TurnLog
    owner: Owner | None = None     # the connection that started it
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    locked: bool = True
    actions: int = 0               # how many actions ran
    outcome: str | None = None     # done | stopped | failed | timeout | skipped | cancelled
    reason: str | None = None
    asked: asyncio.Event = field(default_factory=asyncio.Event)   # told to end
    over: asyncio.Event = field(default_factory=asyncio.Event)    # cleaned up
    task: asyncio.Task[None] | None = None

    def ask(self, outcome: str, reason: str | None) -> bool:
        """Tell it to end. True if this is what ended it."""
        if self.asked.is_set():
            return False
        self.outcome, self.reason = outcome, reason
        self.asked.set()
        return True

    def line(self, event: str, data: dict[str, Any] | None = None) -> None:
        self.tlog.line("routine", event, data)

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "routine": self.routine.name,
            "turn_id": self.turn_id, "locks": sorted(self.routine.locks),
        }


class Routine:
    name: str
    #: The verbs refused while it runs.
    locks: frozenset[str]
    #: It is cut off after this long.
    max_s: float
    #: What a refused command is told.
    busy_message = BUSY_MESSAGE
    #: May :meth:`play` end by itself? Then that is ``done``.
    finishes = False
    #: The outcome when it is stopped, and outcome and reason when its time is up.
    stopped_outcome = "stopped"
    time_up: tuple[str, str | None] = ("timeout", None)

    async def play(self, run: Run) -> None:
        """Run until cancelled, or until its end if it ``finishes``."""
        raise NotImplementedError

    async def stop_moving(self) -> None:
        """Stop every moving part it started. After :meth:`play` has ended."""

    async def cue(self, run: Run) -> None:
        """Show that it is done."""

    async def restore(self) -> None:
        """Put everything back as it was before."""

    async def closing(self, run: Run) -> None:
        """The log lines of its end, and what else must be done by then."""
        run.line("end", {
            "outcome": run.outcome, "reason": run.reason, "actions": run.actions,
        })

    async def released(self, run: Run) -> None:
        """Give back the robot. After ``routine.done``."""

    def status(self, run: Run) -> dict[str, Any]:
        """For ``routine.status``."""
        return run.summary()

    def flipper_stopped(self) -> None:
        """Someone stopped a flipper."""

    async def silence(self) -> bool:
        """Someone stopped the sound. True if it was this routine's."""
        return False


class RoutineRunner:
    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        self._run: Run | None = None
        #: No new run starts: the machine is going down.
        self.closed = False

    @property
    def current(self) -> Run | None:
        return self._run

    # ---- for the turn ----

    def start(
        self, routine: Routine, turn_id: str | None, tlog: TurnLog,
        owner: Owner | None = None,
    ) -> bool:
        """Start ``routine``. The verbs are locked when this returns."""
        if self.closed or self._run is not None:
            why = "the host is stopping" if self.closed else "one is already running"
            log.warning("routine %s not started: %s", routine.name, why)
            return False
        run = self._run = Run(routine, turn_id, tlog, owner)
        run.line("start", {"routine": routine.name, "run_id": run.run_id})
        run.task = asyncio.get_running_loop().create_task(
            self._go(run), name=f"routine-{routine.name}"
        )
        return True

    def end(self, reason: str, turn_id: str) -> None:
        """The answer is here. Returns at once."""
        run = self._run
        if run is not None and run.turn_id == turn_id:
            run.ask("done", reason)

    async def stop(self, reason: str, turn_id: str | None = None) -> bool:
        """Cut it now and wait until it is cleaned up. True if this stopped it."""
        run = self._run
        if run is None or (turn_id is not None and run.turn_id != turn_id):
            return False
        return await self.stop_run(run, run.routine.stopped_outcome, reason)

    async def stop_run(self, run: Run, outcome: str, reason: str | None) -> bool:
        """Cut this run and wait until it is cleaned up. True if this stopped it."""
        stopped = run.ask(outcome, reason)
        await run.over.wait()
        return stopped

    async def settled(self, turn_id: str) -> None:
        """Wait until the turn's run, if it has one, is cleaned up."""
        run = self._run
        if run is not None and run.turn_id == turn_id:
            await run.over.wait()

    async def close(self) -> None:
        """The machine or the host is going down: stop, and start nothing new."""
        self.closed = True
        await self.stop("restart")

    def reopen(self) -> None:
        """The machine isn't going down after all."""
        self.closed = False

    # ---- for the commands ----

    def check(self, verb: str, args: BaseModel) -> None:
        """Raise ``PeripheralBusyError`` if ``verb`` is locked now.

        Speed 0 is a stop, and a stop always works.
        """
        run = self._run
        if run is None or not run.locked or verb not in run.routine.locks:
            return
        if getattr(args, "speed", None) == 0:
            return
        raise PeripheralBusyError(run.routine.busy_message)

    async def silence(self) -> bool:
        """A console stopped the sound. True if a routine was speaking."""
        return self._run is not None and await self._run.routine.silence()

    def flipper_stopped(self) -> None:
        """A console stopped a flipper (S7-08)."""
        if self._run is not None:
            self._run.routine.flipper_stopped()

    def status(self) -> dict[str, Any]:
        run = self._run
        return {"routine": run.routine.status(run) if run is not None and run.locked else None}

    # ---- the run ----

    async def _go(self, run: Run) -> None:
        # The question came from one console. What the routine moves must not
        # belong to it, or closing that console would stop it.
        current_owner.set(None)
        routine = run.routine
        try:
            await self._publish("routine.started", run.summary())
            await self._play(run)
        except Exception:
            log.exception("routine %s failed", routine.name)
            run.ask("failed", "error")
        finally:
            await self._step("stop what moves", routine.stop_moving())
            if run.outcome == "done":
                await self._step("cue", routine.cue(run))
            await self._step("put everything back", routine.restore())
            await self._step("finish", routine.closing(run))
            done = {
                "run_id": run.run_id, "routine": routine.name,
                "turn_id": run.turn_id, "outcome": run.outcome,
            }
            if run.reason is not None:
                done["reason"] = run.reason
            run.locked = False
            await self._step("announce the end", self._publish("routine.done", done))
            self._run = None
            await self._step("free the robot", routine.released(run))
            run.over.set()

    async def _play(self, run: Run) -> None:
        """Play until told to end, until it breaks, or until its time is up."""
        loop = asyncio.get_running_loop()
        play = loop.create_task(run.routine.play(run))
        asked = loop.create_task(run.asked.wait())
        try:
            await asyncio.wait(
                {play, asked}, timeout=run.routine.max_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not run.asked.is_set() and not play.done():
                log.warning("routine %s cut off after %.0f s", run.routine.name,
                            run.routine.max_s)
                run.ask(*run.routine.time_up)
        finally:
            asked.cancel()
            while not play.done():
                play.cancel()
                await asyncio.wait({play}, timeout=_CANCEL_AGAIN_S)
        if play.cancelled():
            return
        error = play.exception()
        if error is not None:
            log.error("routine %s failed", run.routine.name, exc_info=error)
            run.ask("failed", "error")
        elif run.routine.finishes:
            run.ask("done", None)
        elif not run.asked.is_set():
            log.error("routine %s ended by itself", run.routine.name)
            run.ask("failed", "error")

    async def _step(self, what: str, step: Awaitable[None]) -> None:
        try:
            await step
        except Exception:
            log.exception("routine: could not %s", what)

    async def _publish(self, topic: str, data: dict[str, Any]) -> None:
        await self._bus.publish(Event(topic=topic, source="host", data=data))


class _EmptyArgs(BaseModel):
    pass


class _RunArgs(BaseModel):
    routine: Literal["onboarding"]


def register_routine_verbs(
    dispatcher: Dispatcher, runner: RoutineRunner, onboarding: Onboarding | None = None
) -> None:
    @dispatcher.verb("routine.status", args_model=_EmptyArgs)
    async def _routine_status(_args: _EmptyArgs) -> dict[str, Any]:
        return runner.status()

    @dispatcher.verb("routine.run", args_model=_RunArgs)
    async def _routine_run(_args: _RunArgs) -> dict[str, Any]:
        if onboarding is None:
            raise PeripheralUnavailableError("the welcome is not available")
        return await onboarding.begin()

    @dispatcher.verb("routine.skip", args_model=_EmptyArgs)
    async def _routine_skip(_args: _EmptyArgs) -> dict[str, Any]:
        if onboarding is None:
            raise PeripheralUnavailableError("the welcome is not available")
        return await onboarding.skip()

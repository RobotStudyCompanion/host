"""What the routines share: the flippers, the ring and the face.

If a part is missing or breaks, the rest goes on. A flipper that someone uses or
stops is left alone for the rest of the run (S7-08).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any

from rsc_host.hal.base import ServoBackend
from rsc_host.motion import MotionOwners
from rsc_host.peripherals.cyd import CydBridge
from rsc_host.peripherals.flipper import Flipper
from rsc_host.peripherals.ring import Ring
from rsc_host.routines.runner import Routine

log = logging.getLogger(__name__)


class ActionFailed(Exception):
    """A part broke during an action. The rest of the routine goes on."""


class FlipperStopped(Exception):
    """Someone stopped a flipper during a flipper action."""


@dataclass
class Body(Routine):
    flippers: dict[str, Flipper]
    servos: ServoBackend
    motion: MotionOwners
    ring: Ring
    cyd: CydBridge

    def _new_run(self) -> None:
        self._ring_before: tuple[str, dict[str, Any]] | None = None
        self._face_shown = False
        self._moved: set[str] = set()              # flippers it started
        self._flippers_off: str | None = None      # why flipper actions are off
        self._stopped = asyncio.Event()            # someone stopped a flipper

    # ---- flippers ----

    async def _move(self, *moves: tuple[dict[str, float], float]) -> None:
        """Set the speeds, wait, set the next ones; then stop. The waits are
        counted from the start, so the moves don't get longer."""
        loop = asyncio.get_running_loop()
        until = loop.time()
        for speeds, seconds in moves:
            for name, speed in speeds.items():
                await self._drive(name, speed)
            until += seconds
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stopped.wait(), until - loop.time())
                raise FlipperStopped
        await self._stop_flippers()
        if self._moved:
            raise ActionFailed("a flipper did not stop")

    async def _drive(self, name: str, speed: float) -> None:
        if self._stopped.is_set():
            raise FlipperStopped
        flipper = self.flippers[name]
        self._moved.add(name)
        try:
            with self.motion.speed_set(flipper, speed):
                await flipper.set_speed(speed)
        except Exception as exc:
            raise ActionFailed(f"flipper {name}: {exc}") from exc

    async def _stop_flippers(self) -> None:
        for name in list(self._moved):
            flipper = self.flippers[name]
            try:
                with self.motion.flipper_stopped(flipper):
                    await flipper.stop()
            except Exception:
                log.exception("%s routine: could not stop flipper %s", self.name, name)
            else:
                self._moved.discard(name)

    async def stop_moving(self) -> None:
        await self._stop_flippers()

    def _check_flippers(self) -> None:
        """S7-08: someone else's flipper is left alone, for the rest of the run."""
        if self._flippers_off is not None:
            return
        held = self.servos.holding()
        for name, flipper in self.flippers.items():
            if flipper.moving or name in held:
                self._flippers_off = "flipper_moving"

    def flipper_stopped(self) -> None:
        if self._flippers_off is None:
            self._flippers_off = "flipper_stopped"
        self._stopped.set()

    # ---- face and ring: a part that is missing is left out ----

    async def _show(self, face: str) -> None:
        self._face_shown = True
        await self.cyd.show(face)

    async def _show_off(self) -> None:
        if self._face_shown:
            self._face_shown = False
            await self.cyd.show_off()

    def _remember_ring(self) -> None:
        self._ring_before = (self.ring.current_mode or "off", self.ring.current_params)

    async def _light(self, mode: str, params: dict[str, Any]) -> None:
        try:
            await self.ring.set_mode(mode, params)
        except Exception as exc:
            log.warning("%s routine: ring not changed: %s", self.name, exc)

    async def _put_ring_back(self) -> None:
        before, self._ring_before = self._ring_before, None
        if before is not None:
            await self._light(*before)

    # ---- the end ----

    async def restore(self) -> None:
        await self._show_off()
        await self._put_ring_back()

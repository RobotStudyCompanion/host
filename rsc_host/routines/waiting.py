"""The waiting routine: what the robot does while it works on an answer.

Right away, for the whole wait: the face THINKING and a soft blue pulse on the
ring. From about 3 s on, every 4 to 6 s, one action. The actions come from a
shuffled pool (:class:`Pool`).

If a part is missing the rest goes on. A flipper that someone uses or stops is
left alone: flipper actions are skipped for the rest of that wait (S7-08).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rsc_host.hal.base import ServoBackend
from rsc_host.motion import MotionOwners
from rsc_host.peripherals.button_led import ButtonLed
from rsc_host.peripherals.cyd import CydBridge, curated_cyd_verbs
from rsc_host.peripherals.flipper import Flipper
from rsc_host.peripherals.ring import Ring

if TYPE_CHECKING:
    from rsc_host.peripherals.registry import Peripherals
    from rsc_host.routines.runner import Run

log = logging.getLogger(__name__)

# ---- The numbers. Change one, restart the host. Times are in seconds. ----
# (How bright the rainbow is: RAINBOW_LEVEL in peripherals/ring.py.)

# When
FIRST_S = (2.5, 3.5)          # the first action, after the start of the wait
GAP_S = (4.0, 6.0)            # from the start of one action to the next
MAX_S = 240.0                 # the whole routine is cut off after this

# For the whole wait
SIGNAL_FACE = "THINKING"
SIGNAL_RING: dict[str, Any] = {"r": 0, "g": 40, "b": 120, "period_ms": 2000}

# Action "excited": a face and a colour
EXCITED_S = 2.5
EXCITED_FACE = "EXCITED"
EXCITED_RING: dict[str, Any] = {"r": 150, "g": 0, "b": 70}

# Action "rainbow": one turn
RAINBOW_S = 2.5
RAINBOW_TURN_MS = 2500

# Action "flippers": both, opposite ways, out and back. Speeds are -1 to 1.
FLIPPERS_OUT_S = 0.4
FLIPPERS_BACK_S = 0.4
FLIPPERS_OUT = {"left": 1.0, "right": -1.0}
FLIPPERS_BACK = {"left": -1.0, "right": 1.0}

# Action "wave": one flipper, out and back, a few times
WAVE_OUT_S = 0.5
WAVE_BACK_S = 0.5
WAVE_OUT = {"right": 1.0}
WAVE_BACK = {"right": -1.0}
WAVE_TIMES = 2

# The button light, when the answer starts: dark, then full
CUE_DARK_S = 0.15
CUE_FULL_S = 0.7

# --------------------------------------------------------------------------

#: Refused while the routine runs (S7-09).
LOCKS = frozenset({
    "flipper.left", "flipper.right", "flipper.m3",
    "servo.hold", "servo.calibrate", "servo.calibration.reset",
    "ring.mode", "ring.off", "button_led", "cyd.raw",
    *(verb for verb in curated_cyd_verbs() if verb != "cyd.bright"),
})

ACTIONS = ("excited", "flippers", "rainbow", "wave")
FLIPPER_ACTIONS = frozenset({"flippers", "wave"})
FACE_ACTIONS = frozenset({"excited"})                  # change the face
RING_ACTIONS = frozenset({"excited", "rainbow"})       # change the ring


class Pool:
    """The actions in random order, each used once before any comes again.

    It carries on from one question to the next (S7-06). An action that couldn't
    run stays in. When only such actions are left, a new round starts. The last
    action of one round is never the first of the next, unless it is the only
    one that can run.
    """

    def __init__(self, names: tuple[str, ...], rng: random.Random) -> None:
        self._names = names
        self._rng = rng
        self._left: list[str] = []
        self._last: str | None = None

    def reset(self) -> None:
        """A fresh pool: a new participant."""
        self._left, self._last = [], None

    def pick(self, can_run: Callable[[str], bool]) -> str | None:
        """The next action that can run, or None. Doesn't use it up."""
        name = next((n for n in self._left if can_run(n)), None)
        if name is not None:
            return name
        order = list(self._names)
        self._rng.shuffle(order)
        # Asked one by one, in order: an action whose turn never came isn't skipped.
        able = (n for n in order if can_run(n))
        name = next(able, None)
        if name is not None and name == self._last:
            name = next(able, name)
        if name is not None:
            self._left = order
        return name

    def used(self, name: str) -> None:
        self._left.remove(name)
        self._last = name


class _ActionFailed(Exception):
    """A part broke during an action. The rest of the routine goes on."""


class _FlipperStopped(Exception):
    """Someone stopped a flipper during a flipper action."""


@dataclass
class Waiting:
    flippers: dict[str, Flipper]
    servos: ServoBackend
    motion: MotionOwners
    ring: Ring
    cyd: CydBridge
    button_led: ButtonLed

    # Tests pass shorter times.
    first_s: tuple[float, float] = FIRST_S
    gap_s: tuple[float, float] = GAP_S
    max_s: float = MAX_S
    excited_s: float = EXCITED_S
    rainbow_s: float = RAINBOW_S
    flippers_s: tuple[float, float] = (FLIPPERS_OUT_S, FLIPPERS_BACK_S)
    wave_s: tuple[float, float] = (WAVE_OUT_S, WAVE_BACK_S)
    rng: random.Random = field(default_factory=random.Random)

    name = "waiting"
    locks = LOCKS

    def __post_init__(self) -> None:
        self.pool = Pool(ACTIONS, self.rng)
        self._do: dict[str, Callable[[], Awaitable[None]]] = {
            "excited": self._excited, "flippers": self._flippers,
            "rainbow": self._rainbow, "wave": self._wave,
        }
        self._new_run()

    @classmethod
    def of(cls, p: Peripherals, **times: Any) -> Waiting:
        return cls(
            flippers={"left": p.flipper_left, "right": p.flipper_right},
            servos=p.servo_backend, motion=p.motion, ring=p.ring, cyd=p.cyd,
            button_led=p.button_led, **times,
        )

    def _new_run(self) -> None:
        self._ring_before: tuple[str, dict[str, Any]] | None = None
        self._face_shown = False
        self._moved: set[str] = set()              # flippers it started
        self._flippers_off: str | None = None      # why flipper actions are off
        self._stopped = asyncio.Event()            # someone stopped a flipper

    # ---- the routine ----

    async def play(self, run: Run) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time() + self.rng.uniform(*self.first_s)
        self._new_run()
        self._ring_before = (self.ring.current_mode or "off", self.ring.current_params)
        self._check_flippers()
        await self._signal()
        while True:
            await asyncio.sleep(due - loop.time())
            began = loop.time()
            await self._one_action(run)
            due = began + self.rng.uniform(*self.gap_s)

    async def _signal(self) -> None:
        await self._show(SIGNAL_FACE)
        await self._light("pulse", SIGNAL_RING)

    async def _signal_again(self, action: str) -> None:
        """Put back only what the action changed (S7-50): THINKING sent once more
        would restart its movement on the screen."""
        if action in FACE_ACTIONS:
            await self._show(SIGNAL_FACE)
        if action in RING_ACTIONS:
            await self._light("pulse", SIGNAL_RING)

    async def _one_action(self, run: Run) -> None:
        """Run the next action that can. One that can't is logged as skipped."""
        skipped: set[str] = set()

        def _can_run(name: str) -> bool:
            if name in skipped:
                return False
            why = self._why_not(name)
            if why is None:
                return True
            skipped.add(name)
            run.line("action_skipped", {"action": name, "why": why})
            return False

        while (name := self.pool.pick(_can_run)) is not None:
            run.line("action_start", {"action": name})
            try:
                await self._do[name]()
            except _ActionFailed as exc:
                log.warning("waiting routine: action %s failed: %s", name, exc)
                skipped.add(name)
                run.line("action_skipped", {"action": name, "why": "error"})
                await self.stop_moving()
                continue
            except (asyncio.CancelledError, _FlipperStopped) as exc:
                self._ran(run, name, "cut")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                await self.stop_moving()
                return
            self._ran(run, name, "done")
            await self._signal_again(name)
            return

    def _ran(self, run: Run, name: str, how: str) -> None:
        self.pool.used(name)
        run.actions += 1
        run.line("action_end", {"action": name, "how": how})

    def _why_not(self, name: str) -> str | None:
        """Why an action can't run now, or None."""
        if name in FLIPPER_ACTIONS:
            self._check_flippers()
            return self._flippers_off
        if name == "rainbow":
            return None if self.ring.available else "unavailable"
        return None if self.ring.available or self.cyd.available else "unavailable"

    # ---- the actions ----

    async def _excited(self) -> None:
        await self._show(EXCITED_FACE)
        await self._light("solid", EXCITED_RING)
        await asyncio.sleep(self.excited_s)

    async def _rainbow(self) -> None:
        await self._light("rainbow", {"period_ms": RAINBOW_TURN_MS})
        await asyncio.sleep(self.rainbow_s)

    async def _flippers(self) -> None:
        out_s, back_s = self.flippers_s
        await self._move((FLIPPERS_OUT, out_s), (FLIPPERS_BACK, back_s))

    async def _wave(self) -> None:
        out_s, back_s = self.wave_s
        await self._move(*[(WAVE_OUT, out_s), (WAVE_BACK, back_s)] * WAVE_TIMES)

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
                raise _FlipperStopped
        await self.stop_moving()
        if self._moved:
            raise _ActionFailed("a flipper did not stop")

    async def _drive(self, name: str, speed: float) -> None:
        if self._stopped.is_set():
            raise _FlipperStopped
        flipper = self.flippers[name]
        self._moved.add(name)
        try:
            with self.motion.speed_set(flipper, speed):
                await flipper.set_speed(speed)
        except Exception as exc:
            raise _ActionFailed(f"flipper {name}: {exc}") from exc

    async def stop_moving(self) -> None:
        for name in list(self._moved):
            flipper = self.flippers[name]
            try:
                with self.motion.flipper_stopped(flipper):
                    await flipper.stop()
            except Exception:
                log.exception("waiting routine: could not stop flipper %s", name)
            else:
                self._moved.discard(name)

    def _check_flippers(self) -> None:
        """S7-08: someone else's flipper is left alone, for the rest of the wait."""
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

    async def _light(self, mode: str, params: dict[str, Any]) -> None:
        try:
            await self.ring.set_mode(mode, params)
        except Exception as exc:
            log.warning("waiting routine: ring not changed: %s", exc)

    # ---- the end ----

    async def cue(self, run: Run) -> None:
        await self.button_led.cue_flash(CUE_DARK_S, CUE_FULL_S)
        run.line("cue")

    async def restore(self) -> None:
        if self._face_shown:
            self._face_shown = False
            await self.cyd.show_off()
        before, self._ring_before = self._ring_before, None
        if before is not None:
            await self._light(*before)

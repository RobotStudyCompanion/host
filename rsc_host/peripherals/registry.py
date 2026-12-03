"""Wire the peripheral layer to the dispatcher, event bus, and HAL backends.

Called once from :mod:`rsc_host.__main__` at startup. Responsible for:

  1. Constructing HAL backends per config (fake or pi).
  2. ``await backend.start()`` for each.
  3. Constructing peripherals atop the backends.
  4. Registering their verbs on the passed :class:`Dispatcher`.
  5. Wiring the arcade button's edge callback to publish events.

Returns a :class:`Peripherals` handle that can be ``stop()``'d cleanly on
shutdown.

Pin ownership
-------------
GPIO 12 appears twice on this chassis: the J6 header carries both M1_PWM (a
third flipper position) and the NeoPixel ring's data line. Only one of them can
own the line. The third flipper is off by default, and the servo backend is
handed pins for *fitted* flippers only — claiming GPIO 12 for a servo nobody
installed makes the ring fail to initialise with a message about DMA rather
than about pin ownership, which is a long way to walk for a line no one uses.
:func:`setup` refuses to start with both enabled.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, field_validator

from rsc_host.config import AudioSettings, RingSettings, SerialSettings, ServoSettings
from rsc_host.errors import PeripheralUnavailableError
from rsc_host import power
from rsc_host.state import StateStore
from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.motion import MotionOwners
from rsc_host.protocol import Event
from rsc_host.hal.base import (
    AudioBackend,
    GpioInputBackend,
    GpioPwmBackend,
    RingBackend,
    SerialBackend,
    ServoBackend,
)
from rsc_host.peripherals.audio import Audio
from rsc_host.peripherals.button import ArcadeButton
from rsc_host.peripherals.button_led import ButtonLed
from rsc_host.peripherals.cyd import CydBridge, curated_cyd_verbs
from rsc_host.peripherals.flipper import Flipper
from rsc_host.peripherals.ring import Ring, registered_modes as ring_modes

if TYPE_CHECKING:
    from rsc_host.routines import RoutineRunner

log = logging.getLogger(__name__)


# ---- Wiring config ----


@dataclass(frozen=True, slots=True)
class Pinout:
    """Physical pin assignments.

    Defaults match the tested wiring: ring on M1_PWM/J6 = 12, flippers on
    M2/M3 = 13/26, arcade button on 23 with its LED on 24 through Q1.

    ``ring_pin`` and ``flipper_m3_pin`` are the same line on purpose — that is
    how the board is wired. ``m3_enabled`` decides which of them gets it, and
    the ring wins unless the third flipper is explicitly fitted.
    """

    flipper_left_pin: int = 13    # M2_PWM / J7
    flipper_right_pin: int = 26   # M3_PWM / J8 — used as right in the test rig
    flipper_m3_pin: int = 12      # M1_PWM / J6 — shared with the ring
    ring_pin: int = 12            # M1_PWM / J6; PWM0, which is why it needs root
    ring_pixel_count: int = 16
    button_pin: int = 23          # idles low, needs a pull-down
    button_led_pin: int = 24      # via Q1; the gate floats when the line frees
    # M3 flipper is soft-disabled by default (hardware not fitted).
    m3_enabled: bool = False


@dataclass
class Peripherals:
    """Handle to running peripherals; used for lifecycle management."""

    servo_backend: ServoBackend
    ring_backend: RingBackend
    gpio_in_backend: GpioInputBackend
    gpio_pwm_backend: GpioPwmBackend
    serial_backend: SerialBackend
    audio_backend: AudioBackend

    flipper_left: Flipper
    flipper_right: Flipper
    flipper_m3: Flipper
    ring: Ring
    button: ArcadeButton
    button_led: ButtonLed
    cyd: CydBridge
    audio: Audio
    motion: MotionOwners
    # power.LogindPower on the Pi, power.FakePower on the fake backend.
    power: power.LogindPower | power.FakePower
    cyd_control_task: asyncio.Task | None = None
    # Stops a running answer for robot.stop_all; True if one was running.
    # Chat starts after the peripherals, so __main__ sets this once it has.
    stop_answer: Callable[[], Awaitable[bool]] | None = None
    # True while a voice turn owns the speaker and microphone (V9): the two
    # audio stop verbs then stop the turn. __main__ sets it with stop_answer.
    voice_busy: Callable[[], bool] | None = None
    # The routines, which Stop all and a power change stop first. __main__ sets
    # it with stop_answer.
    routines: RoutineRunner | None = None
    # ``audio.mic_mute``'s own path (screen and event included), which a press
    # that starts listening uses to unmute (V8). Set by setup().
    set_mic_mute: Callable[[bool], Awaitable[dict]] | None = None

    async def stop(self) -> None:
        """Stop peripherals in reverse order of construction, then backends.

        Every step is isolated. One peripheral refusing to stop must not strand
        the rest — least of all leave a servo turning because the ring helper
        socket happened to be gone.
        """

        async def _quietly(what: str, coro) -> None:
            try:
                await coro
            except Exception:
                log.exception("failed to stop %s", what)

        if self.cyd_control_task is not None:
            self.cyd_control_task.cancel()
        await _quietly("audio capture", self.audio.stop_capture())
        await _quietly("audio playback", self.audio.stop_play())
        await _quietly("cyd", self.cyd.stop())
        await _quietly("ring", self.ring.stop())
        await _quietly("button led", self.button_led.stop())
        for flipper in (self.flipper_left, self.flipper_right, self.flipper_m3):
            await _quietly(f"flipper {flipper.id}", flipper.stop())
        # Belt and braces: cease every pulse train before the lines are freed.
        await _quietly("servos", self.servo_backend.stop_all())

        for be in (
            self.serial_backend,
            self.audio_backend,
            self.gpio_pwm_backend,
            self.gpio_in_backend,
            self.ring_backend,
            self.servo_backend,
        ):
            await _quietly(f"backend {type(be).__name__}", be.stop())


# ---- Backend factory ----


def _servo_pins(pinout: Pinout) -> dict[str, int]:
    """Pins for the flippers that are actually fitted.

    ``m3`` is included only when enabled, so the ring keeps GPIO 12 in the
    default build.
    """
    pins = {
        "left": pinout.flipper_left_pin,
        "right": pinout.flipper_right_pin,
    }
    if pinout.m3_enabled:
        pins["m3"] = pinout.flipper_m3_pin
    return pins


def _build_backends(
    backend: str,
    pinout: Pinout,
    audio: AudioSettings,
    servo: ServoSettings,
    ring: RingSettings,
    serial: SerialSettings,
    state: StateStore | None = None,
) -> tuple[
    ServoBackend, RingBackend, GpioInputBackend, GpioPwmBackend,
    SerialBackend, AudioBackend,
]:
    if backend == "fake":
        # Imported lazily to keep import cost off the pi path too.
        from rsc_host.hal.fake import (
            FakeAudio,
            FakeGpioInput,
            FakeGpioPwm,
            FakeRing,
            FakeSerial,
            FakeServo,
        )

        return (
            FakeServo(state=state),
            FakeRing(pixel_count=pinout.ring_pixel_count),
            FakeGpioInput(),
            FakeGpioPwm(),
            FakeSerial(),
            FakeAudio(state=state),
        )

    if backend != "pi":
        raise ValueError(f"unknown backend: {backend!r} (expected 'fake' or 'pi')")

    # Imported lazily so laptop dev (backend=fake) needs neither lgpio,
    # rpi_ws281x, neopixel, gpiozero, nor numpy installed.
    from rsc_host.hal.dsp import CaptureConfig
    from rsc_host.hal.pi import (
        PiAudioBackend,
        PiGpioInputBackend,
        PiGpioPwmBackend,
        PiRingBackend,
        PiSerialBackend,
        PiServoBackend,
        ServoCalibration,
    )

    calibration = {
        "left": ServoCalibration(
            null_us=servo.left_null_us,
            span_us=servo.left_span_us,
            invert=servo.left_invert,
            min_us=servo.min_us,
            max_us=servo.max_us,
        ),
        "right": ServoCalibration(
            null_us=servo.right_null_us,
            span_us=servo.right_span_us,
            invert=servo.right_invert,
            min_us=servo.min_us,
            max_us=servo.max_us,
        ),
        "m3": ServoCalibration(
            null_us=servo.m3_null_us,
            span_us=servo.m3_span_us,
            invert=servo.m3_invert,
            min_us=servo.min_us,
            max_us=servo.max_us,
        ),
    }

    capture = CaptureConfig(
        device_rate=audio.device_rate,
        device_channels=audio.device_channels,
        frame_ms=audio.frame_ms,
        channel_mode=audio.channel_mode,
        dc_block=audio.dc_block,
        stream_rate=audio.stream_rate,
        hpf_hz=audio.hpf_hz,
        hpf_mode=audio.hpf_mode,
        gain_db=audio.gain_db,
        aec=audio.aec,
        aec_tail_ms=audio.aec_tail_ms,
        aec_delay_ms=audio.aec_delay_ms,
    )

    return (
        PiServoBackend(
            _servo_pins(pinout),
            calibration,
            chip=servo.gpiochip,
            deadband=servo.deadband,
            idle_ms=servo.idle_ms,
            state=state,
        ),
        PiRingBackend(
            pixel_count=pinout.ring_pixel_count,
            mode=ring.mode,
            socket_path=ring.socket,
            brightness=ring.brightness,
            gpio=pinout.ring_pin,
            white_mode=ring.white_mode,
        ),
        PiGpioInputBackend(pins=[pinout.button_pin]),
        PiGpioPwmBackend(pins=[pinout.button_led_pin]),
        PiSerialBackend(
            device=serial.device,
            baudrate=serial.baudrate,
            required=serial.required,
        ),
        PiAudioBackend(
            input_device=audio.input_device,
            output_device=audio.output_device,
            capture=capture,
            mixer_card=audio.mixer_card,
            apply_mixer_preset=audio.apply_mixer_preset,
            state=state,
        ),
    )


# ---- Verb argument schemas ----
#
# Peripheral verbs live here rather than inside each peripheral module because
# they're wire-facing (pydantic) — the peripheral classes stay HAL-facing.


class _FlipperArgs(BaseModel):
    speed: float = Field(..., ge=-1.0, le=1.0)
    ramp_ms: int = Field(0, ge=0, le=10_000)


class _FlipperStopArgs(BaseModel):
    pass


class _RingModeArgs(BaseModel):
    mode: str
    params: dict[str, Any] = Field(default_factory=dict)


class _ButtonLedArgs(BaseModel):
    mode: str
    params: dict[str, Any] = Field(default_factory=dict)


class _CydCuratedArgs(BaseModel):
    """Args common to every curated cyd.* verb: an optional string value."""

    value: str | None = None


class _CydRawArgs(BaseModel):
    line: str


class _AudioPlayUrlArgs(BaseModel):
    url: str = Field(max_length=2048)
    preempt: bool = False


class _AudioSelftestArgs(BaseModel):
    """Record a short clip, write it to disk, optionally play it straight back."""

    seconds: float = Field(default=3.0, ge=0.5, le=30.0)
    playback: bool = True
    path: str = Field(default="/tmp/rsc_selftest.wav", max_length=512)
    normalise: bool = True
    target_dbfs: float = Field(default=-3.0, ge=-40.0, le=0.0)
    settle_ms: int = Field(
        default=250,
        ge=0,
        le=2000,
        description=(
            "Audio discarded from the front of the capture. The ADC settles "
            "over roughly the first quarter second and emits a transient far "
            "above the speech that follows — left in, it lands as a clipped "
            "peak and a click, and makes the peak reading meaningless. The "
            "legacy test rig dropped the same 250 ms."
        ),
    )

    @field_validator("path")
    @classmethod
    def _wav_in_tmp(cls, path: str) -> str:
        # Any client can call this verb, and the daemon's own folders will soon
        # hold chats and logs. A .wav directly inside /tmp is all it needs.
        p = PurePosixPath(path)
        if p.parent != _SELFTEST_DIR or p.suffix != ".wav" or p.stem in ("", "."):
            raise ValueError("path must be a .wav file directly inside /tmp")
        return path


_SELFTEST_DIR = PurePosixPath("/tmp")


class _ServoCalibrationArgs(BaseModel):
    """Read calibration. Omit ``id`` for every servo."""

    id: str | None = None


class _PowerArgs(BaseModel):
    """Confirmation is explicit and has no default.

    A caller that forgets it gets INVALID_ARGS rather than a powered-off robot,
    which matters because these verbs are reachable from any client, not only
    the console with its confirm dialog.
    """

    confirm: bool
    delay_s: float = Field(default=2.0, ge=0.0, le=60.0)


class _ServoHoldStopArgs(BaseModel):
    id: str | None = None


class _ServoHoldArgs(BaseModel):
    """Pulse one servo at a fixed width so its behaviour can be watched.

    This is the instrument the null measurement needs. Ordinary operation
    ceases pulses when stopped, because pulsing at neutral is the loudest thing
    on the microphone — so a stationary servo is normally not driven at all,
    and there is nothing to observe.
    """

    id: str
    us: int | None = Field(default=None, ge=500, le=2500)


class _ServoCalibrateArgs(BaseModel):
    """Adjust one servo's calibration. Omitted fields are left alone.

    ``null_us`` is where the servo is genuinely still; ``span_us`` is the
    deflection that means full speed, and is where a speed mismatch between two
    physical servos gets corrected. They are different quantities — changing
    one does not imply the other.
    """

    id: str
    null_us: int | None = Field(default=None, ge=500, le=2500)
    span_us: int | None = Field(default=None, ge=1, le=800)
    invert: bool | None = None
    persist: bool = False


class _CaptureTuneArgs(BaseModel):
    """Live capture-chain changes. Omitted fields are left alone.

    Device rate, channel count and frame length are deliberately absent: they
    need the ALSA device reopened, so they belong in the unit file rather than
    on the wire.
    """

    channel_mode: str | None = Field(
        default=None, description="left | right | sum | diff | mono"
    )
    dc_block: bool | None = None
    stream_rate: int | None = Field(default=None, ge=8000, le=48000)
    hpf_hz: float | None = Field(default=None, ge=0.0, le=1000.0)
    hpf_mode: str | None = Field(default=None, description="movavg | butter | off")
    gain_db: float | None = Field(default=None, ge=-40.0, le=40.0)
    aec: str | None = Field(default=None, description="off | speex | webrtc")
    aec_tail_ms: int | None = Field(default=None, ge=0, le=1000)
    aec_delay_ms: int | None = Field(default=None, ge=0, le=1000)


class _MixerGetArgs(BaseModel):
    names: list[str] | None = Field(default=None, max_length=64)


class _MixerSetArgs(BaseModel):
    name: str = Field(max_length=128)
    value: str = Field(max_length=64)


class _VolumeArgs(BaseModel):
    percent: int = Field(ge=0, le=100)
    persist: bool = False
    # False sets (and persists) the volume without touching mute, so a client
    # saving its settings doesn't unmute the speaker.
    unmute: bool = True


class _MuteArgs(BaseModel):
    muted: bool = True


class _EmptyArgs(BaseModel):
    pass


# ---- Setup ----



# ---- CYD front-panel control ----


async def _cyd_control_loop(
    bus: EventBus,
    audio_be: AudioBackend,
    cyd: CydBridge,
    _power_from_panel,
) -> None:
    """Make the front-panel knob and buttons do something.

    The CYD bridge parses ``host_vol``, ``host_mute`` and ``host_mic`` into
    events, but until now nothing subscribed, so turning the knob published
    into the void. This closes that loop.

    Only ``source == "cyd"`` events are acted on. The verbs publish their own
    ``audio.volume`` and ``audio.mute`` events, and reacting to those would
    have the daemon answering itself.

    The volume the knob sets is *not* persisted. Someone fiddling with a
    physical control is not declaring a preference, and writing the file on
    every step of a turn would hammer the SD card. ``audio.volume`` with
    ``persist: true`` is how a deliberate choice gets kept.
    """
    # Topic is mapped explicitly, not derived from the incoming name.
    # Stripping the "host_" prefix looks tidy and produces "audio.vol" and
    # "audio.mic", while the verbs publish "audio.volume" and "audio.mic_mute"
    # — so the same state change would carry two different topic names
    # depending on which surface caused it, and a client watching one would
    # silently miss the other.
    handlers: dict[str, tuple[str | None, object]] = {
        "host_vol": (
            "audio.volume",
            lambda data: audio_be.set_volume(int(data.get("value", 0))),
        ),
        "host_mute": ("audio.mute", lambda _data: _toggle_mute(audio_be)),
        "host_mic": ("audio.mic_mute", lambda _data: _toggle_mic(audio_be)),
        # The panel already asks the user to confirm before sending
        # host_poweroff — it stashes the command and only emits it when YES is
        # pressed. Demanding a second confirmation the panel has no way to
        # give would make the button permanently dead.
        "host_poweroff": (
            "system.poweroff",
            lambda _data: _power_from_panel("poweroff"),
        ),
        "host_reboot": ("system.reboot", lambda _data: _power_from_panel("reboot")),
        # The screen restarted and shows nothing definite. Push the audio state
        # again; nothing changed on the host, so no event goes out.
        "host_ready": (None, lambda _data: _audio_state(audio_be)),
    }
    async with bus.subscribe() as queue:
        while True:
            event = await queue.get()
            if event.source != "cyd":
                continue
            entry = handlers.get(event.topic)
            if entry is None:
                continue
            topic, handler = entry
            try:
                result = await handler(event.data or {})
            except Exception:
                # A front-panel press must never take the daemon down, and the
                # person pressing it has no console to read a traceback from.
                log.exception("cyd control %s failed", event.topic)
                continue
            if result is None:
                continue  # nothing happened, e.g. a refused shutdown
            # Push back even though the press came from the panel. Its mute
            # flags are its own and it flips them blind, so after a press the
            # two sides may disagree; this is where that gets corrected.
            await cyd.push_state(
                volume=result.get("volume"),
                muted=result.get("muted"),
                mic_muted=result.get("mic_muted"),
            )
            if topic is not None:
                await bus.publish(
                    Event(topic=topic, source="host", data=dict(result))
                )


def _make_power_from_panel(power_change):
    """Bind the panel's power requests to the same path the verbs use.

    A refusal returns None, so the control loop publishes nothing: the robot
    did not change, and an event would tell every console it had.
    """
    async def _power_from_panel(action: str) -> dict | None:
        result = await power_change(action, power.DEFAULT_DELAY)
        if not result.get("scheduled"):
            log.warning("panel %s refused: %s", action, result.get("reason"))
            return None
        return result
    return _power_from_panel


async def _audio_state(audio_be: AudioBackend) -> dict:
    """Volume, mute and mic mute, in the keys ``CydBridge.push_state`` reads."""
    volume = await audio_be.get_volume()
    mic = await audio_be.get_mic_mute()
    return {
        "volume": volume.get("volume"),
        "muted": volume.get("muted"),
        "mic_muted": mic.get("mic_muted"),
    }


async def _toggle_mute(audio_be: AudioBackend) -> dict:
    """The CYD sends a press, not a state, so the host owns the toggle."""
    current = await audio_be.get_volume()
    return await audio_be.set_mute(not current.get("muted", False))


async def _toggle_mic(audio_be: AudioBackend) -> dict:
    current = await audio_be.get_mic_mute()
    return await audio_be.set_mic_mute(not current.get("mic_muted", False))


async def setup(
    dispatcher: Dispatcher,
    bus: EventBus,
    backend: str = "fake",
    pinout: Pinout | None = None,
    *,
    audio_settings: AudioSettings | None = None,
    servo_settings: ServoSettings | None = None,
    ring_settings: RingSettings | None = None,
    serial_settings: SerialSettings | None = None,
    state: StateStore | None = None,
) -> Peripherals:
    """Build backends + peripherals, register verbs, start everything.

    Args:
        dispatcher: verb registry to populate.
        bus:        event bus peripherals publish onto.
        backend:    ``"fake"`` or ``"pi"``.
        pinout:     pin assignments. Derived from the settings groups when
                    omitted, which is the normal path.
        audio_settings / servo_settings / ring_settings / serial_settings:
                    groups from :mod:`rsc_host.config`; defaults are the values
                    measured on the chassis.
    """
    audio_cfg = audio_settings or AudioSettings()
    servo_cfg = servo_settings or ServoSettings()
    ring_cfg = ring_settings or RingSettings()
    serial_cfg = serial_settings or SerialSettings()
    # Durable user settings. __main__ passes the daemon's one store (chat,
    # settings and research mode share it); a test rig without one gets its
    # own, so the fake backend exercises the same persistence path the robot
    # uses.
    store = state if state is not None else StateStore()

    if pinout is None:
        pinout = Pinout(
            ring_pin=ring_cfg.gpio,
            ring_pixel_count=ring_cfg.pixels,
            m3_enabled=servo_cfg.m3_enabled,
        )

    if pinout.m3_enabled and pinout.flipper_m3_pin == pinout.ring_pin:
        raise ValueError(
            f"GPIO{pinout.ring_pin} cannot drive both the third flipper and the "
            "NeoPixel ring. Set RSC_HOST_M3_ENABLED=false, or move one of them "
            "with RSC_HOST_RING_GPIO — noting the ring needs a PWM-capable pin, "
            "and GPIO21 (PCM) would break I2S audio."
        )

    # Backends
    servo_be, ring_be, gpio_in_be, gpio_pwm_be, serial_be, audio_be = _build_backends(
        backend, pinout, audio_cfg, servo_cfg, ring_cfg, serial_cfg, store
    )
    for be in (servo_be, ring_be, gpio_in_be, gpio_pwm_be, serial_be, audio_be):
        await be.start()
    # Shutdown follows the backend too: the fake one never calls busctl, so a
    # laptop session cannot power off the laptop.
    power_ctl = power.FakePower() if backend == "fake" else power.LogindPower()

    # Peripherals
    flipper_left = Flipper("left", servo_be, bus)
    flipper_right = Flipper("right", servo_be, bus)
    flipper_m3 = Flipper("m3", servo_be, bus, enabled=pinout.m3_enabled)

    ring = Ring(ring_be, bus)
    button = ArcadeButton(pinout.button_pin, gpio_in_be, bus)
    button_led = ButtonLed(pinout.button_led_pin, gpio_pwm_be, bus)
    cyd = CydBridge(serial_be, bus)
    audio = Audio(audio_be, bus)

    await button.start()
    await cyd.start()
    # Ask the panel whether it can be told about volume state. Old firmware
    # cannot, and says so; the daemon carries on either way and enables itself
    # the moment new firmware appears (here or on host_ready), with no config
    # to remember.
    await cyd.probe_push_support()
    # Firmware keeps no copy of these, so it shows nothing definite until told.
    # The backends have already restored a saved volume by this point. A no-op
    # on old firmware.
    await cyd.push_state(**await _audio_state(audio_be))
    # A shutdown blanks the screen, and the screen stays powered through a
    # reboot. Then ask what it shows rather than setting a face: the face is
    # the screen's to keep.
    await cyd.screen_on()
    # In case the host crashed while a routine was showing a face.
    await cyd.show_off()
    await cyd.request_report()

    flippers = {
        "left": flipper_left,
        "right": flipper_right,
        "m3": flipper_m3,
    }

    # Who answers for each moving part, so it stops when they disconnect.
    motion = MotionOwners()

    async def _stop_flipper(flipper: Flipper) -> None:
        with motion.flipper_stopped(flipper):
            await flipper.stop()

    def _console_stops_flipper() -> None:
        """S7-08: a running routine then leaves the flippers alone. Called
        before the stop, so the routine can't start one again after it."""
        if peripherals.routines is not None:
            peripherals.routines.flipper_stopped()

    # ---- Verb registration ----

    def register_flipper(name: str, flipper: Flipper) -> None:
        @dispatcher.verb(f"flipper.{name}", args_model=_FlipperArgs)
        async def _handler(args: _FlipperArgs) -> dict:
            if args.speed == 0:
                _console_stops_flipper()
            with motion.speed_set(flipper, args.speed):
                await flipper.set_speed(args.speed, ramp_ms=args.ramp_ms)
            return {
                "id": flipper.id,
                "speed": args.speed,
                "enabled": flipper.enabled,
            }

        @dispatcher.verb(f"flipper.{name}.stop", args_model=_FlipperStopArgs)
        async def _stop_handler(_args: _FlipperStopArgs) -> dict:
            _console_stops_flipper()
            await _stop_flipper(flipper)
            return {"id": flipper.id, "speed": 0.0}

    for _name, _flipper in flippers.items():
        register_flipper(_name, _flipper)

    @dispatcher.verb("flipper.stop_all", args_model=_EmptyArgs)
    async def _flipper_stop_all(_args: _EmptyArgs) -> dict:
        """Stop every flipper at once — the verb a panicking client wants."""
        _console_stops_flipper()
        await asyncio.gather(*(_stop_flipper(f) for f in flippers.values()))
        return {"stopped": sorted(flippers)}

    # ---- Servo calibration ----

    @dispatcher.verb("servo.calibration", args_model=_ServoCalibrationArgs)
    async def _servo_calibration(args: _ServoCalibrationArgs) -> dict:
        return {"calibration": servo_be.calibration(args.id)}

    @dispatcher.verb("servo.hold", args_model=_ServoHoldArgs)
    async def _servo_hold(args: _ServoHoldArgs) -> dict:
        """Drive one servo at a fixed pulse width until released.

        Defaults to the servo's stored null. Watch the flipper: below the true
        null it creeps one way, above it the other, and at the null it is
        still. Release when done — a held servo keeps pulsing, and pulsing at
        neutral is what adds +17 dB above 8 kHz to the microphone.
        """
        with motion.hold_started(args.id):
            return await servo_be.hold_pulse(args.id, args.us)

    @dispatcher.verb("servo.hold.stop", args_model=_ServoHoldStopArgs)
    async def _servo_hold_stop(args: _ServoHoldStopArgs) -> dict:
        """Stop holding, and cease pulses. Omit ``id`` to release all."""
        with motion.hold_stopped(args.id):
            return await servo_be.release_hold(args.id)

    @dispatcher.verb("servo.calibration.store", args_model=_EmptyArgs)
    async def _servo_calibration_store(_args: _EmptyArgs) -> dict:
        """Keep the calibration measured since the daemon started."""
        return servo_be.store_calibration()

    @dispatcher.verb("servo.calibration.reset", args_model=_EmptyArgs)
    async def _servo_calibration_reset(_args: _EmptyArgs) -> dict:
        """Discard measured calibration and return to the shipped values."""
        return servo_be.reset_calibration()

    @dispatcher.verb("servo.calibrate", args_model=_ServoCalibrateArgs)
    async def _servo_calibrate(args: _ServoCalibrateArgs) -> dict:
        changes = {
            key: value
            for key, value in (
                ("null_us", args.null_us),
                ("span_us", args.span_us),
                ("invert", args.invert),
            )
            if value is not None
        }
        if not changes:
            raise ValueError(
                "nothing to change; pass at least one of null_us, span_us, invert"
            )
        updated = servo_be.set_calibration(args.id, **changes)
        stored = servo_be.store_calibration() if args.persist else {"stored": False}
        return {
            "id": args.id,
            "calibration": updated,
            "persisted": bool(stored.get("stored")),
            "hint": (
                "kept across restarts"
                if stored.get("stored")
                else "in memory only, lost on restart; pass persist:true or "
                     "call servo.calibration.store once a second run agrees"
            ),
        }

    # ---- Ring ----

    @dispatcher.verb("ring.mode", args_model=_RingModeArgs)
    async def _ring_mode_handler(args: _RingModeArgs) -> dict:
        # An unknown mode raises KeyError and an unavailable ring raises
        # PeripheralUnavailableError; the dispatcher maps both onto proper wire
        # codes, so neither needs translating here.
        await ring.set_mode(args.mode, args.params)
        return {"mode": args.mode, "params": args.params}

    @dispatcher.verb("ring.off", args_model=_EmptyArgs)
    async def _ring_off_handler(_args: _EmptyArgs) -> dict:
        await ring.stop()
        return {"mode": None}

    @dispatcher.verb("ring.modes", args_model=_EmptyArgs)
    async def _ring_modes_handler(_args: _EmptyArgs) -> dict:
        return {"modes": list(ring_modes())}

    @dispatcher.verb("ring.status", args_model=_EmptyArgs)
    async def _ring_status_handler(_args: _EmptyArgs) -> dict:
        status = dict(ring_be.status())
        status["current_mode"] = ring.current_mode
        # So a console that connects late can show the colour, not only the
        # mode (step 3c, RC4).
        status["current_params"] = ring.current_params
        return status

    @dispatcher.verb("button_led", args_model=_ButtonLedArgs)
    async def _button_led_handler(args: _ButtonLedArgs) -> dict:
        await button_led.set_mode(args.mode, args.params)
        return {"mode": args.mode}

    # CYD curated verbs — register each name in the map.
    def register_cyd(verb_name: str) -> None:
        @dispatcher.verb(verb_name, args_model=_CydCuratedArgs)
        async def _handler(args: _CydCuratedArgs) -> dict:
            sent = await cyd.send_curated(verb_name, args.value)
            return {"verb": verb_name, "value": sent}

    for verb_name in curated_cyd_verbs():
        register_cyd(verb_name)

    @dispatcher.verb("cyd.raw", args_model=_CydRawArgs)
    async def _cyd_raw_handler(args: _CydRawArgs) -> dict:
        await cyd.send_raw(args.line)
        return {"line": args.line}

    # ---- Audio verbs ----

    @dispatcher.verb("audio.play_url", args_model=_AudioPlayUrlArgs)
    async def _audio_play_url(args: _AudioPlayUrlArgs) -> dict:
        # Fetch and play. Kept simple: download whole file, then play.
        # Streaming from URL directly to the sink is a later refinement.
        import urllib.request

        audio.check_free()  # again in play(), after the download

        def _fetch() -> bytes:
            with urllib.request.urlopen(args.url, timeout=10) as resp:
                return resp.read()

        try:
            wav_bytes = await asyncio.to_thread(_fetch)
        except Exception as exc:
            raise ValueError(f"failed to fetch {args.url}: {exc}") from exc
        await audio.play(wav_bytes, preempt=args.preempt)
        return {"bytes": len(wav_bytes)}

    async def _stop_voice() -> bool:
        """V9: during a voice turn, the audio stops act as ``chat.stop``."""
        if peripherals.voice_busy is None or not peripherals.voice_busy():
            return False
        if peripherals.stop_answer is not None:
            await peripherals.stop_answer()
        return True

    @dispatcher.verb("audio.stop_play", args_model=_EmptyArgs)
    async def _audio_stop_play(_args: _EmptyArgs) -> dict:
        # In the welcome only the line being spoken goes silent.
        if peripherals.routines is not None and await peripherals.routines.silence():
            return {}
        if not await _stop_voice():
            await audio.stop_play()
        return {}

    @dispatcher.verb("audio.capture.stop", args_model=_EmptyArgs)
    async def _audio_capture_stop(_args: _EmptyArgs) -> dict:
        if not await _stop_voice():
            await audio.stop_capture()
        return {}

    @dispatcher.verb("audio.devices", args_model=_EmptyArgs)
    async def _audio_devices(_args: _EmptyArgs) -> dict:
        return await audio_be.list_devices()

    @dispatcher.verb("audio.selftest", args_model=_AudioSelftestArgs)
    async def _audio_selftest(args: _AudioSelftestArgs) -> dict:
        """Record, measure, write, play back — the whole audio path in one verb.

        Capture and playback are the only subsystems that cannot be checked by
        eye, and a deaf microphone produces a file of exactly the right length
        full of near-silence. Returning levels alongside the path means a dead
        input reads as a number rather than as a file nobody opens.

        Blocks for roughly ``seconds`` twice over when playback is on — once
        recording, once playing.
        """
        import io
        import math
        import wave

        import numpy as np

        audio.check_idle()

        fmt = audio.capture_format()
        rate = int(fmt["samplerate"])
        channels = int(fmt["channels"])
        width = int(fmt["sample_width"])

        queue = await audio.start_capture()
        chunks: list[bytes] = []
        loop = asyncio.get_running_loop()
        # Record the settling time on top of the requested duration, so the
        # caller still gets the seconds they asked for after the trim.
        settle_s = args.settle_ms / 1000.0
        deadline = loop.time() + args.seconds + settle_s
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    frame = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError:
                    break
                if frame == b"":
                    break  # sentinel: capture ended on its own
                chunks.append(frame)
        finally:
            await audio.stop_capture(queue)
        audio.check_free()  # a voice turn may have taken the microphone over

        pcm = b"".join(chunks)
        if not pcm:
            raise PeripheralUnavailableError(
                "capture produced no audio; check `arecord -l` and the mixer"
            )

        # Trim the ADC settling transient. Computed in whole frames, so the
        # offset always lands on a sample boundary — a byte-misaligned trim
        # turns every sample after it into noise.
        frame_bytes = width * channels
        skip = int(rate * settle_s) * frame_bytes
        if 0 < skip < len(pcm):
            pcm = pcm[skip:]

        def _write_and_measure() -> dict:
            # O_NOFOLLOW: /tmp is shared, and a link planted at the path must
            # not turn this write into one somewhere else.
            fd = os.open(
                args.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644
            )
            with os.fdopen(fd, "wb") as fh, wave.open(fh, "wb") as w:
                w.setnchannels(channels)
                w.setsampwidth(width)
                w.setframerate(rate)
                w.writeframes(pcm)
            xs = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)

            def dbfs(v: float) -> float:
                return round(20 * math.log10(v / 32768), 1) if v > 0 else -120.0

            peak = dbfs(float(np.abs(xs).max()))
            rms = dbfs(float(np.sqrt((xs**2).mean())))
            return {
                "peak_dbfs": peak,
                "rms_dbfs": rms,
                # Speech runs 12–18 dB. Much higher means one spike dominates
                # — a transient or a knock, not the voice — and the peak
                # reading says nothing about the recording as a whole.
                "crest_db": round(peak - rms, 1),
                "clipped_samples": int((np.abs(xs) >= 32767).sum()),
            }

        levels = await asyncio.to_thread(_write_and_measure)

        frames = len(pcm) // (width * channels)
        result = {
            "path": args.path,
            "bytes": len(pcm),
            "seconds": round(frames / rate, 3),
            "settle_ms_discarded": args.settle_ms,
            "format": fmt,
            "played": False,
            **levels,
        }

        if args.playback:
            # Normalise the playback copy, never the file on disk.
            #
            # Speech captured at a sane level peaks around -14 dBFS, and the
            # JST speaker is small and already at 0 dB output, so playing the
            # raw samples back is barely audible — which reads as "playback is
            # broken" when the recording is in fact fine. The legacy rig
            # normalised for exactly this reason.
            #
            # The file stays untouched so it remains an honest artefact for
            # analysis, and the gain applied is reported so nobody mistakes a
            # loud playback for a hot recording.
            def _playback_bytes() -> tuple[bytes, float]:
                if not args.normalise:
                    with open(args.path, "rb") as fh:
                        return fh.read(), 0.0
                xs = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
                peak = float(np.abs(xs).max())
                if peak <= 0:
                    with open(args.path, "rb") as fh:
                        return fh.read(), 0.0
                target = 32768.0 * (10.0 ** (args.target_dbfs / 20.0))
                # Capped at 20x (26 dB), which only bites below about
                # -29 dBFS peak. Without a ceiling a near-silent capture gets
                # lifted until its noise floor fills the speaker, which sounds
                # like a fault rather than like silence.
                gain = min(target / peak, 20.0)
                loud = np.clip(xs * gain, -32768, 32767).astype(np.int16)
                buf = io.BytesIO()
                with wave.open(buf, "wb") as w:
                    w.setnchannels(channels)
                    w.setsampwidth(width)
                    w.setframerate(rate)
                    w.writeframes(loud.tobytes())
                return buf.getvalue(), round(20 * math.log10(gain), 1)

            wav_bytes, gain_db = await asyncio.to_thread(_playback_bytes)
            await audio.play(wav_bytes, preempt=True)
            result["played"] = True
            result["playback_gain_db"] = gain_db
        return result

    # ---- Capture chain tuning ----
    #
    # These expose the measured recipe as live controls rather than baking it
    # into the source: channel choice, DC removal, wire rate, high-pass corner,
    # make-up gain and the echo-canceller hook. A calibration session can walk
    # the same ground the test rig walks, against the running daemon.

    @dispatcher.verb("audio.capture.config", args_model=_EmptyArgs)
    async def _audio_capture_config(_args: _EmptyArgs) -> dict:
        return audio_be.capture_config()

    @dispatcher.verb("audio.capture.tune", args_model=_CaptureTuneArgs)
    async def _audio_capture_tune(args: _CaptureTuneArgs) -> dict:
        changes = args.model_dump(exclude_none=True)
        if not changes:
            raise ValueError("nothing to change; pass at least one parameter")
        # Rejects an invalid combination without disturbing the running chain,
        # so a bad tune costs a failed command rather than a capture session.
        config = audio.retune(**changes)
        return config

    @dispatcher.verb("audio.capture.stats", args_model=_EmptyArgs)
    async def _audio_capture_stats(_args: _EmptyArgs) -> dict:
        """Live levels — the daemon's equivalent of ``rsc-test meter``.

        ``input_*`` is the device before processing, which is where a wrong
        analogue gain shows up; ``output_*`` is what reaches the wire.
        """
        return audio_be.capture_stats()

    @dispatcher.verb("audio.capture.stats.reset", args_model=_EmptyArgs)
    async def _audio_capture_stats_reset(_args: _EmptyArgs) -> dict:
        audio_be.reset_capture_stats()
        return {"reset": True}

    # ---- Mixer control ----
    #
    # Gain belongs in the analogue boost ahead of the ADC, not the digital
    # Capture control behind it. Boost lifts the signal relative to the noise
    # floor; Capture lifts both equally.

    @dispatcher.verb("audio.mixer.get", args_model=_MixerGetArgs)
    async def _audio_mixer_get(args: _MixerGetArgs) -> dict:
        return await audio_be.mixer_get(args.names)

    @dispatcher.verb("audio.mixer.set", args_model=_MixerSetArgs)
    async def _audio_mixer_set(args: _MixerSetArgs) -> dict:
        return await audio_be.mixer_set(args.name, args.value)

    @dispatcher.verb("audio.mixer.preset", args_model=_EmptyArgs)
    async def _audio_mixer_preset(_args: _EmptyArgs) -> dict:
        return {"applied": await audio_be.mixer_apply_preset()}

    @dispatcher.verb("audio.mixer.store", args_model=_EmptyArgs)
    async def _audio_mixer_store(_args: _EmptyArgs) -> dict:
        """Keep the mixer changes made since the daemon started."""
        return await audio_be.mixer_store()

    @dispatcher.verb("audio.mixer.reset", args_model=_EmptyArgs)
    async def _audio_mixer_reset(_args: _EmptyArgs) -> dict:
        """Discard stored changes and go back to the shipped preset."""
        return await audio_be.mixer_reset()

    # ---- Volume ----

    async def _apply_volume(percent: int, persist: bool, unmute: bool) -> dict:
        result = await audio_be.set_volume(percent, persist=persist, unmute=unmute)
        await cyd.push_state(volume=result.get("volume"), muted=result.get("muted"))
        await bus.publish(
            Event(topic="audio.volume", source="host", data=dict(result))
        )
        return result

    @dispatcher.verb("audio.volume", args_model=_VolumeArgs)
    async def _audio_volume(args: _VolumeArgs) -> dict:
        """Set output volume, 0..100, where 100 is 0 dB.

        ``persist`` keeps it across a restart; without it the setting lasts
        until the daemon stops. ``unmute: false`` leaves mute as it is.
        """
        return await _apply_volume(args.percent, args.persist, args.unmute)

    @dispatcher.verb("audio.volume.get", args_model=_EmptyArgs)
    async def _audio_volume_get(_args: _EmptyArgs) -> dict:
        return await audio_be.get_volume()

    @dispatcher.verb("audio.mute", args_model=_MuteArgs)
    async def _audio_mute(args: _MuteArgs) -> dict:
        """Mute or unmute output. Never persisted — see the backend."""
        result = await audio_be.set_mute(args.muted)
        await cyd.push_state(muted=result.get("muted"))
        await bus.publish(
            Event(topic="audio.mute", source="host", data=dict(result))
        )
        return result

    async def _set_mic_mute(muted: bool) -> dict:
        result = await audio_be.set_mic_mute(muted)
        await cyd.push_state(mic_muted=result.get("mic_muted"))
        await bus.publish(
            Event(topic="audio.mic_mute", source="host", data=dict(result))
        )
        return result

    @dispatcher.verb("audio.mic_mute", args_model=_MuteArgs)
    async def _audio_mic_mute(args: _MuteArgs) -> dict:
        """Disconnect or reconnect the microphone in hardware."""
        return await _set_mic_mute(args.muted)

    # ---- Status ----

    # Named peripherals.status, not status: __main__ owns the bare "status"
    # verb (version, verb list, subscriber count) and registering it twice
    # raises at boot.
    # ---- Power ----

    async def _prepare_for_power_change(action: str) -> None:
        """Leave the hardware safe before the machine goes down.

        systemd would stop the unit anyway, but only after logind has begun
        the transition — and a servo that keeps pulsing through it is a servo
        driving into an unpowered gearbox. Stopping first costs milliseconds.
        """
        async def _try(what: str, coro) -> None:
            # Every step here is best-effort. A ring helper that already died
            # must not stop the machine going down — the operator asked for
            # shutdown, and refusing it because the lights would not turn off
            # is the wrong answer.
            try:
                await coro
            except Exception:
                log.warning("pre-%s: %s failed", action, what, exc_info=True)

        # The routine first: it could move a flipper again, and when it ends it
        # puts the ring's light back.
        if peripherals.routines is not None:
            await _try("stop the routine", peripherals.routines.close())

        # Through the stop verbs' path, so a running ramp is cancelled (it
        # would otherwise drive the servo again) and each flipper publishes
        # its state. Then cease every pulse train, as before.
        for flipper in flippers.values():
            await _try(f"stop flipper {flipper.id}", _stop_flipper(flipper))
        await _try("stop servos", servo_be.stop_all())

        async def _release_holds() -> None:
            with motion.hold_stopped(None):
                await servo_be.release_hold()

        await _try("release holds", _release_holds())
        await _try("ring off", ring.set_mode("off"))
        # A dark screen says the robot is going down; a face still animating
        # through a shutdown looks like a crash. Not a mood: that would be
        # saved on the screen and still showing after the reboot.
        await _try("screen off", cyd.screen_off())
        await bus.publish(
            Event(topic=f"system.{action}", source="host", data={"pending": True})
        )

    async def _power_change(action: str, delay_s: float) -> dict:
        """Ask first, then make the hardware safe, then go down.

        A refusal returns logind's answer and touches nothing, so a robot
        whose polkit rule is missing does not look as if it is shutting down.
        """
        allowed = await power_ctl.status()
        if not allowed["allowed"]:
            return {"scheduled": False, **allowed}
        await _prepare_for_power_change(action)

        async def _failed(reason: str) -> None:
            # logind said no after the caller was told yes: the robot stays up.
            # Light the screen again and tell every console it isn't going down.
            if peripherals.routines is not None:
                peripherals.routines.reopen()
            await cyd.screen_on()
            await bus.publish(
                Event(
                    topic=f"system.{action}",
                    source="host",
                    data={"scheduled": False, "failed": True, "reason": reason},
                )
            )

        return await power_ctl.request(action, delay_s, on_failure=_failed)

    @dispatcher.verb("system.power_status", args_model=_EmptyArgs)
    async def _system_power_status(_args: _EmptyArgs) -> dict:
        """Whether the daemon may power the machine down, and why not if not."""
        return await power_ctl.status()

    @dispatcher.verb("system.poweroff", args_model=_PowerArgs)
    async def _system_poweroff(args: _PowerArgs) -> dict:
        """Shut the robot down. Requires ``confirm: true``."""
        if not args.confirm:
            raise ValueError("poweroff requires confirm:true")
        return await _power_change("poweroff", args.delay_s)

    @dispatcher.verb("system.reboot", args_model=_PowerArgs)
    async def _system_reboot(args: _PowerArgs) -> dict:
        """Reboot the robot. Requires ``confirm: true``."""
        if not args.confirm:
            raise ValueError("reboot requires confirm:true")
        return await _power_change("reboot", args.delay_s)

    @dispatcher.verb("peripherals.status", args_model=_EmptyArgs)
    async def _peripherals_status(_args: _EmptyArgs) -> dict:
        """One-shot snapshot of every peripheral.

        Deliberately tolerant: a peripheral that cannot answer reports its
        error inline rather than failing the whole call, because the times you
        most want a status snapshot are the times something is broken.
        """

        def _safe(fn, *args):
            try:
                return fn(*args)
            except Exception as exc:
                return {"error": f"{type(exc).__name__}: {exc}"}

        return {
            "backend": backend,
            "flippers": {
                name: {
                    "speed": flipper.current_speed,
                    "enabled": flipper.enabled,
                }
                for name, flipper in flippers.items()
            },
            "servo_calibration": _safe(servo_be.calibration),
            "ring": {
                **_safe(ring_be.status),
                "current_mode": ring.current_mode,
            },
            "button_led": {"mode": button_led.current_mode},
            # Whether settings survive a restart, and where they live. Worth a
            # place in the snapshot: a user whose stored tweak silently failed
            # to persist has no other way to find out.
            "state": _safe(store.status),
            "cyd": {
                "available": getattr(serial_be, "available", True),
                # False means the panel's volume and mute icons are its own
                # guess and will drift from the host. Visible here so the
                # disagreement is diagnosable rather than merely confusing.
                "state_push": cyd.supports_push,
                # False means the firmware never reports, so ``state`` is only
                # what the host last sent. Same object as cyd.state's data.
                "reports": cyd.reports,
                "state": cyd.snapshot(),
            },
            "audio": {
                "capturing": audio.is_capturing,
                "playing": audio.is_playing,
                "capture": _safe(audio_be.capture_config),
            },
            "pinout": {
                "flipper_left": pinout.flipper_left_pin,
                "flipper_right": pinout.flipper_right_pin,
                "flipper_m3": pinout.flipper_m3_pin if pinout.m3_enabled else None,
                "ring": pinout.ring_pin,
                "button": pinout.button_pin,
                "button_led": pinout.button_led_pin,
            },
        }

    log.info(
        "peripherals ready: backend=%s, servo_pins=%s, ring=%s, state=%s, cyd_verbs=%d",
        backend,
        _servo_pins(pinout),
        ring_be.status(),
        store.status(),
        len(curated_cyd_verbs()),
    )

    # Started here rather than by the caller: the loop is part of what makes
    # the peripherals work, and Peripherals.stop() owns its cancellation.
    control_task = asyncio.create_task(
        _cyd_control_loop(
            bus, audio_be, cyd, _make_power_from_panel(_power_change)
        ),
        name="cyd-control",
    )

    peripherals = Peripherals(
        servo_backend=servo_be,
        ring_backend=ring_be,
        gpio_in_backend=gpio_in_be,
        gpio_pwm_backend=gpio_pwm_be,
        serial_backend=serial_be,
        audio_backend=audio_be,
        flipper_left=flipper_left,
        flipper_right=flipper_right,
        flipper_m3=flipper_m3,
        ring=ring,
        button=button,
        button_led=button_led,
        cyd=cyd,
        audio=audio,
        motion=motion,
        power=power_ctl,
        cyd_control_task=control_task,
        set_mic_mute=_set_mic_mute,
    )

    # ---- Stop everything ----

    async def _stop_all() -> list[str]:
        """Stop everything that moves, lights, plays, records or answers.

        Each part goes through its usual stop path, so it publishes its usual
        event and motion ownership is cleared. A part that fails is logged and
        the rest still stop. Volume, mute, mic mute, the face and the screen
        are left alone. Returns the parts that were running, in this order.
        """
        stopped: list[str] = []

        async def _part(name: str, stop: Callable[[], Awaitable[bool]]) -> None:
            try:
                if await stop():
                    stopped.append(name)
            except Exception:
                log.exception("robot.stop_all: stopping %s failed", name)

        async def _routine() -> bool:
            routines = peripherals.routines
            return routines is not None and await routines.stop("stopped_by_user")

        async def _flippers() -> bool:
            # One at a time, so one that fails can't leave another turning.
            ran = False
            for flipper in flippers.values():
                moving = flipper.moving
                try:
                    await _stop_flipper(flipper)
                except Exception:
                    log.exception("robot.stop_all: stopping flipper %s failed", flipper.id)
                    continue
                ran = ran or moving
            return ran

        async def _holds() -> bool:
            with motion.hold_stopped(None):
                released = await servo_be.release_hold()
            return bool(released.get("released"))

        async def _chat() -> bool:
            stop_answer = peripherals.stop_answer
            return stop_answer is not None and await stop_answer()

        async def _playback() -> bool:
            playing = audio.is_playing
            await audio.stop_play()
            return playing

        async def _capture() -> bool:
            capturing = audio.is_capturing
            await audio.stop_capture()
            return capturing

        async def _ring() -> bool:
            # Through ring.mode, not ring.off: only ring.mode publishes, and
            # every console must see the ring go dark (Kevin, 21 Nov).
            if ring.current_mode in (None, "off"):
                return False
            await ring.set_mode("off")
            return True

        async def _button_led() -> bool:
            if button_led.current_mode == "off":
                return False
            await button_led.set_mode("off")
            return True

        # The routine first: it could start a flipper again, and when it ends it
        # puts the ring's light back.
        await _part("routine", _routine)
        # Holds before flippers: stopping a flipper also ends its servo's
        # hold, which would hide that one was running.
        await _part("holds", _holds)
        await _part("flippers", _flippers)
        await _part("chat", _chat)
        await _part("playback", _playback)
        await _part("capture", _capture)
        await _part("ring", _ring)
        await _part("button_led", _button_led)
        order = (
            "routine", "flippers", "holds", "chat", "playback", "capture", "ring",
            "button_led",
        )
        return [name for name in order if name in stopped]

    @dispatcher.verb("robot.stop_all", args_model=_EmptyArgs)
    async def _robot_stop_all(_args: _EmptyArgs) -> dict:
        """Stop all (step 3c, RV7/RV9): never fails; the parts that were running."""
        return {"stopped": await _stop_all()}

    return peripherals
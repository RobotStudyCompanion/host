"""Entry point for ``python -m rsc_host`` / ``rsc-host``.

Boots peripherals (fake or pi HAL), starts the WebSocket server, waits for
SIGINT/SIGTERM, then shuts everything down cleanly.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from pydantic import BaseModel

from rsc_host import __version__
from rsc_host.audio_endpoints import build_audio_in_handler, build_audio_out_handler
from rsc_host.auth import TokenAuth
from rsc_host.chat import ChatServices, start_services
from rsc_host.config import Config, load_from_env
from rsc_host.discovery import DiscoveryInfo, ServiceAdvertiser, resolve_robot_name
from rsc_host.dispatch import default_dispatcher, verb
from rsc_host.events import default_bus
from rsc_host.file_endpoints import build_file_download_handler, build_file_upload_handler
from rsc_host.peripherals.registry import setup as setup_peripherals
from rsc_host.routines import Onboarding, Waiting
from rsc_host.server import Server, build_ssl_context
from rsc_host.state import StateStore, bump_startup_count
from rsc_host.voice import VoiceIO

log = logging.getLogger(__name__)

#: Raised by one at every start (``startup_count.json``); None without a
#: writable state folder. Set by :func:`_run`.
_startup_count: int | None = None


# ---- Baseline verbs ----
#
# ``status`` and ``ping`` are always available regardless of peripheral state.
# Peripheral-specific verbs are registered by peripherals.registry.setup().


class _EmptyArgs(BaseModel):
    pass


@verb("status", args_model=_EmptyArgs)
async def _status(_args: _EmptyArgs) -> dict:
    """Return daemon version, registered verbs, subscriber count, and the
    start counter (a console that sees it change knows the daemon restarted)."""
    return {
        "version": __version__,
        "verbs": default_dispatcher.registered_verbs(),
        "subscribers": default_bus.subscriber_count(),
        "startup_count": _startup_count,
    }


@verb("ping", args_model=_EmptyArgs)
async def _ping(_args: _EmptyArgs) -> dict:
    """Trivial liveness verb."""
    return {"pong": True}


class _HistoryArgs(BaseModel):
    since_seq: int | None = None
    limit: int | None = None
    topic: str | None = None


@verb("events.history", args_model=_HistoryArgs)
async def _events_history(args: _HistoryArgs) -> dict:
    """Replay recent events from the bus's ring buffer.

    Returns ``{"events": [...], "latest_seq": N}``. Events are ordered
    oldest → newest. Filtered by ``since_seq`` (only events with
    ``seq >= since_seq``) and/or ``topic`` (exact match).
    """
    events = default_bus.history(since_seq=args.since_seq, limit=args.limit)
    if args.topic is not None:
        events = [e for e in events if e.topic == args.topic]
    return {
        "events": [e.model_dump(mode="json") for e in events],
        "latest_seq": default_bus.latest_seq(),
    }


# ---- Bootstrap ----


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


async def _run(config: Config, *, shutdown: asyncio.Event | None = None) -> None:
    """Run the daemon until SIGINT/SIGTERM, or until ``shutdown`` is set
    (tests pass their own event)."""
    global _startup_count
    auth = TokenAuth(config.token)
    ssl_ctx = None
    if config.tls_enabled:
        assert config.tls_cert and config.tls_key
        ssl_ctx = build_ssl_context(config.tls_cert, config.tls_key)

    log.info(
        "rsc-host %s starting (backend=%s, tls=%s, bind=%s:%d)",
        __version__,
        config.backend,
        config.tls_enabled,
        config.bind,
        config.port,
    )
    log.info(
        "audio: %s @ %d Hz x%d -> %d Hz mono (%s, hpf=%.0f Hz, aec=%s); "
        "ring mode=%s; servo idle=%d ms",
        config.audio.input_device,
        config.audio.device_rate,
        config.audio.device_channels,
        config.audio.stream_rate,
        config.audio.channel_mode,
        config.audio.hpf_hz,
        config.audio.aec,
        config.ring.mode,
        config.servo.idle_ms,
    )

    # One state store for everything that persists: the peripherals'
    # settings, the start counter, chat, settings and research mode.
    store = StateStore()
    _startup_count = bump_startup_count(store)
    log.info("startup_count %s", _startup_count)

    # Boot peripherals BEFORE the server, so verbs are registered and the
    # arcade button's edge callback is live before any client can connect.
    peripherals = await setup_peripherals(
        default_dispatcher, default_bus,
        backend=config.backend,
        audio_settings=config.audio,
        servo_settings=config.servo,
        ring_settings=config.ring,
        serial_settings=config.serial,
        state=store,
    )

    # Chat after the peripherals, failing soft: the robot still works without.
    services: ChatServices | None = None
    try:
        services = await start_services(
            default_dispatcher, default_bus, store,
            chat_settings=config.chat,
            startup_count=_startup_count,
            voice_settings=config.voice,
            voice_io=VoiceIO.of(peripherals, config.audio),
            waiting=Waiting.of(peripherals),
            onboarding=Onboarding.of(peripherals),
        )
    except Exception:
        log.exception("chat could not start; the rest of the daemon runs without it")
    else:
        # robot.stop_all (registered by setup) stops a running answer too.
        peripherals.stop_answer = services.stop_answer
        # The audio stop verbs stop a voice turn (V9).
        peripherals.voice_busy = services.robot.voice_busy
        # Stop all, a power change and a flipper stop reach the routine.
        peripherals.routines = services.routines

    server = Server(
        dispatcher=default_dispatcher,
        bus=default_bus,
        auth=auth,
        bind=config.bind,
        port=config.port,
        ssl_context=ssl_ctx,
        motion=peripherals.motion,
        on_close=services.connection_closed if services is not None else None,
    )

    # Binary audio endpoints. Path routing lives in Server; the handlers here
    # own the connection lifecycle for their path.
    server.add_path_handler("/audio/out", build_audio_out_handler(peripherals.audio))
    server.add_path_handler("/audio/in", build_audio_in_handler(peripherals.audio))

    # Files in chats and the export (step 4). Without chat both answer
    # chat_unavailable.
    robot_name = config.robot_name or resolve_robot_name()
    chat_service = services.chat if services is not None else None
    server.add_path_handler(
        "/files/upload", build_file_upload_handler(lambda: chat_service)
    )
    server.add_path_handler(
        "/files/download",
        build_file_download_handler(
            lambda: chat_service, robot_name=robot_name, host_version=__version__
        ),
    )

    if shutdown is None:
        shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except NotImplementedError:
            pass  # Windows: no signal handlers on the loop

    await server.start()

    # LAN discovery — best effort, non-fatal on failure.
    advertiser: ServiceAdvertiser | None = None
    if config.advertise:
        advertiser = ServiceAdvertiser(
            DiscoveryInfo(
                robot_name=robot_name,
                port=config.port,
                tls=config.tls_enabled,
            )
        )
        await advertiser.start()

    try:
        await shutdown.wait()
    finally:
        log.info("shutdown requested; stopping")
        # Chat first: it cuts the socket to Ollama, so a running answer can't
        # hold the process past the unit's TimeoutStopSec (REVIEW-2 X13).
        if services is not None:
            await services.stop()
        if advertiser is not None:
            await advertiser.stop()
        await server.stop()
        await peripherals.stop()


def main() -> int:
    """Entry point exposed via [project.scripts]. Returns exit code."""
    try:
        config = load_from_env()
    except (RuntimeError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    _configure_logging(config.log_level)

    try:
        asyncio.run(_run(config))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Chat on the robot (step 3), and what it needs around it.

:func:`start_services` builds and starts, in order: settings, research mode,
the robot's state, voice and chat, and registers their verbs. ``__main__`` calls it
after the peripherals and stops the result *first* on shutdown, before the
server and the peripherals, so a running answer is cut and ends with reason
``restart`` well inside the unit's ``TimeoutStopSec`` (REVIEW-2 X13).

The verbs are registered before anything can fail, so a robot whose chat
couldn't start still answers ``chat.status`` with ``available: false`` and the
reason, and refuses the other chat verbs with ``PERIPHERAL_UNAVAILABLE``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from rsc_host.chat.llm import LlmClient
from rsc_host.chat.service import SOURCE_CONSOLE, ChatService, register_chat_verbs
from rsc_host.config import ChatSettings, VoiceSettings
from rsc_host.dispatch import Dispatcher
from rsc_host.errors import PeripheralBusyError
from rsc_host.events import EventBus
from rsc_host.motion import Owner
from rsc_host.research import Research, register_research_verbs
from rsc_host.robot_state import RobotState
from rsc_host.routines import Onboarding, RoutineRunner, Waiting, register_routine_verbs
from rsc_host.settings import Settings, register_settings_verbs
from rsc_host.state import StateStore
from rsc_host.voice import Voice, VoiceIO

log = logging.getLogger(__name__)

#: A participant code during the welcome (S8-28).
WAIT_FOR_WELCOME = "Wait until the welcome has ended."


@dataclass
class ChatServices:
    settings: Settings
    research: Research
    robot: RobotState
    chat: ChatService
    voice: Voice
    routines: RoutineRunner
    onboarding: Onboarding | None = None

    async def stop_answer(self) -> bool:
        """``robot.stop_all``'s part: stop a running answer as ``chat.stop`` does.
        True if one was running."""
        return await self.chat.stop_turn("stopped_by_user", stopped_by=SOURCE_CONSOLE)

    async def connection_closed(self, owner: Owner) -> None:
        """A control connection ended: the welcome it started is cancelled."""
        if self.onboarding is not None:
            await self.onboarding.connection_closed(owner)

    async def stop(self) -> None:
        """The routine first (it puts the ring and the face back), chat (cuts
        Ollama, ends the turn), the button watcher, then the log, so the turn's
        last lines are written."""
        for what, coro in (
            ("routines", self.routines.close()),
            ("chat", self.chat.stop()),
            ("voice", self.voice.stop()),
            ("robot state", self.robot.stop()),
            ("research log", self.research.stop()),
        ):
            try:
                await coro
            except Exception:
                log.exception("failed to stop %s", what)


async def start_services(
    dispatcher: Dispatcher,
    bus: EventBus,
    store: StateStore,
    *,
    chat_settings: ChatSettings,
    startup_count: int | None,
    voice_settings: VoiceSettings | None = None,
    voice_io: VoiceIO | None = None,
    waiting: Waiting | None = None,
    onboarding: Onboarding | None = None,
) -> ChatServices:
    settings = Settings(store, bus)
    research = Research(store, bus, startup_count)
    robot = RobotState(bus, research)
    voice = Voice(voice_io, voice_settings or VoiceSettings())
    voice.busy = lambda: robot.busy
    if voice_io is not None:
        robot.light = voice_io.button_led
        voice_io.audio.guard = robot.audio_held
        voice_io.audio.busy_message = robot.busy_message
        voice_io.audio.answering = lambda: robot.busy
    unavailable = None
    if not store.available or startup_count is None:
        unavailable = f"no writable state folder ({store.reason})"
    routines = RoutineRunner(bus)
    chat = ChatService(
        bus=bus,
        directory=store.directory,
        unavailable_reason=unavailable,
        startup_count=startup_count,
        robot=robot,
        settings=settings,
        research=research,
        llm=LlmClient(chat_settings.ollama_url, chat_settings.model),
        voice=voice,
        routines=routines,
        waiting=waiting,
        onboarding=onboarding,
    )
    if onboarding is not None:
        onboarding.connect(chat, routines)
    robot.actions = chat
    research.header_info = chat.header_info

    async def _participant_changed() -> None:
        if waiting is not None:
            waiting.pool.reset()   # S7-06
        await chat.clear_active()
        if research.participant is not None:   # S8-03: a new code, not a cleared one
            await settings.change(onboarding=True)

    def _check_participant() -> None:
        if onboarding is not None and onboarding.running:
            raise PeripheralBusyError(WAIT_FOR_WELCOME)

    register_settings_verbs(dispatcher, settings)
    register_research_verbs(
        dispatcher, research,
        is_busy=lambda: robot.busy,
        on_participant_change=_participant_changed,
        check_participant=_check_participant,
    )
    register_chat_verbs(dispatcher, chat)
    register_routine_verbs(dispatcher, routines, onboarding)
    dispatcher.check = routines.check

    await research.start()
    await robot.start()
    await chat.start()
    await voice.start()
    return ChatServices(
        settings=settings, research=research, robot=robot, chat=chat, voice=voice,
        routines=routines, onboarding=onboarding,
    )

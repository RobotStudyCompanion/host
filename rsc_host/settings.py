"""Settings kept on the robot (S2, S3-12, S3-13): the system prompt, the
onboarding switch and whether typed questions are answered aloud (D6), in
``settings.json`` in the state folder.

On the robot rather than in a browser, because the robot works without a
computer: its own button asks questions (step 6). The onboarding switch on means
"not welcomed yet" (step 8): the end of the welcome and Skip turn it off, a new
participant code turns it on. Every change is published as
``settings.changed``, with the same data as ``settings.get``.

An empty prompt means "use the default", and ``settings.get`` says so by
returning ``""`` beside ``default_system_prompt``. The default is fixed text,
with no date or name in it, so the model's prompt cache stays valid (S3-27).
"""
from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from rsc_host.dispatch import Dispatcher
from rsc_host.events import EventBus
from rsc_host.protocol import Event
from rsc_host.state import StateStore

log = logging.getLogger(__name__)

STATE_KEY = "settings"
MAX_PROMPT_CHARS = 2000

#: S3-27 (C5: up to 3-4 sentences).
DEFAULT_SYSTEM_PROMPT = (
    "You are the Robot Study Companion, a friendly desk robot that helps a student "
    "study. Answer in plain English in at most three or four short sentences, "
    "without lists or formatting, because your answers may be read aloud. "
    "If you are not sure, say so."
)


class Settings:
    def __init__(self, store: StateStore, bus: EventBus) -> None:
        self._store = store
        self._bus = bus
        saved = store.read(STATE_KEY)
        prompt = saved.get("system_prompt")
        self.system_prompt = (
            prompt if isinstance(prompt, str) and len(prompt) <= MAX_PROMPT_CHARS else ""
        )
        if not self.system_prompt.strip():
            self.system_prompt = ""
        onboarding = saved.get("onboarding")
        self.onboarding = onboarding if isinstance(onboarding, bool) else True
        self.speak_typed = saved.get("speak_typed") is True

    @property
    def effective_prompt(self) -> str:
        """What the model reads: the saved prompt, or the default."""
        return self.system_prompt or DEFAULT_SYSTEM_PROMPT

    def snapshot(self) -> dict[str, Any]:
        return {
            "system_prompt": self.system_prompt,
            "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
            "onboarding": self.onboarding,
            "speak_typed": self.speak_typed,
        }

    async def change(
        self,
        *,
        system_prompt: str | None = None,
        onboarding: bool | None = None,
        speak_typed: bool | None = None,
    ) -> dict[str, Any]:
        changed = False
        if system_prompt is not None:
            if len(system_prompt) > MAX_PROMPT_CHARS:
                raise ValueError(f"system_prompt is at most {MAX_PROMPT_CHARS} characters")
            prompt = system_prompt if system_prompt.strip() else ""
            if prompt != self.system_prompt:
                self.system_prompt, changed = prompt, True
        if onboarding is not None and onboarding != self.onboarding:
            self.onboarding, changed = onboarding, True
        if speak_typed is not None and speak_typed != self.speak_typed:
            self.speak_typed, changed = speak_typed, True
        if changed:
            try:
                self._store.write(
                    STATE_KEY,
                    {
                        "system_prompt": self.system_prompt,
                        "onboarding": self.onboarding,
                        "speak_typed": self.speak_typed,
                    },
                )
            except OSError as exc:
                log.warning("settings not saved: %s", exc)
            await self._bus.publish(
                Event(topic="settings.changed", source="host", data=self.snapshot())
            )
        return self.snapshot()


class _SettingsSetArgs(BaseModel):
    system_prompt: str | None = Field(default=None, max_length=MAX_PROMPT_CHARS)
    onboarding: bool | None = None
    speak_typed: bool | None = None


class _EmptyArgs(BaseModel):
    pass


def register_settings_verbs(dispatcher: Dispatcher, settings: Settings) -> None:
    @dispatcher.verb("settings.get", args_model=_EmptyArgs)
    async def _settings_get(_args: _EmptyArgs) -> dict:
        return settings.snapshot()

    @dispatcher.verb("settings.set", args_model=_SettingsSetArgs)
    async def _settings_set(args: _SettingsSetArgs) -> dict:
        return await settings.change(
            system_prompt=args.system_prompt,
            onboarding=args.onboarding,
            speak_typed=args.speak_typed,
        )

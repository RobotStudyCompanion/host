"""Settings on the robot (S2, S3-12, S3-13)."""
from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest

from rsc_host.events import EventBus
from rsc_host.protocol import ErrorCode
from rsc_host.settings import DEFAULT_SYSTEM_PROMPT, Settings
from rsc_host.state import StateStore
from tests.chat_rig import Rig
from tests.fake_ollama import FakeOllama


@pytest.fixture
def fake() -> Iterator[FakeOllama]:
    with FakeOllama() as f:
        yield f


@pytest.fixture
async def rig(tmp_path, fake) -> AsyncIterator[Rig]:
    r = await Rig(tmp_path, fake).start()
    yield r
    await r.stop()


async def test_defaults(rig) -> None:
    assert await rig.ok("settings.get") == {
        "system_prompt": "",
        "default_system_prompt": DEFAULT_SYSTEM_PROMPT,
        "onboarding": True,
        "speak_typed": False,
    }


async def test_set_get_event_and_saved(rig, tmp_path) -> None:
    result = await rig.ok("settings.set", system_prompt="Be brief.", onboarding=False)
    assert result["system_prompt"] == "Be brief." and result["onboarding"] is False
    assert await rig.ok("settings.get") == result
    await rig.until(lambda: rig.of("settings.changed"))
    assert rig.of("settings.changed")[-1] == result
    again = Settings(StateStore(tmp_path), EventBus())
    assert again.snapshot() == result


async def test_unchanged_publishes_nothing(rig) -> None:
    await rig.ok("settings.set", onboarding=True)
    assert not rig.of("settings.changed")


async def test_limit_and_empty_means_default(rig) -> None:
    assert (await rig.cmd("settings.set", system_prompt="x" * 2001)).code == ErrorCode.INVALID_ARGS
    await rig.ok("settings.set", system_prompt="x" * 2000)
    result = await rig.ok("settings.set", system_prompt="   ")
    assert result["system_prompt"] == ""
    assert rig.services.settings.effective_prompt == DEFAULT_SYSTEM_PROMPT


async def test_model_reads_the_saved_prompt(rig, fake) -> None:
    r = await rig.send()
    await rig.done(r["turn_id"])
    assert fake.chat_requests()[-1]["messages"][0]["content"] == DEFAULT_SYSTEM_PROMPT
    await rig.ok("settings.set", system_prompt="You are a pirate.")
    r = await rig.send()
    await rig.done(r["turn_id"])
    assert fake.chat_requests()[-1]["messages"][0] == {
        "role": "system", "content": "You are a pirate."
    }

# SPDX-License-Identifier: MIT
"""The echo engine: it hears where a speech starts and ends, by how loud it is, and says it back
(docs/decisions/0032-the-agent-process.md, decision 3)."""

import asyncio
import uuid
from contextlib import aclosing
from datetime import UTC, datetime

import pytest
from robot import RATE, loud, silence, tone

from ai_cloud.conversation.adapters.echo import EchoEngine
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import (
    Finished,
    Heard,
    SpeechEnded,
    SpeechEvent,
    SpeechStarted,
    Voice,
)
from ai_cloud.conversation.settings import EchoSettings

pytestmark = pytest.mark.anyio

SETTINGS = EchoSettings(level=0.01, silence=0.6, shortest=0.3, longest=2, answer_wait=1.5)
# What it hears at once: 50 ms, as the room gives it.
PIECE = RATE // 20 * 2
NO_WORDS = Heard("", final=True)


def engine() -> EchoEngine:
    now = datetime.now(UTC)
    conversation = Conversation(
        id=uuid.uuid7(),
        home_id=uuid.uuid7(),
        device_id=uuid.uuid7(),
        registered=now,
        trigger="wake_word",
        battery=None,
        charging=None,
        time_zone="Asia/Ho_Chi_Minh",
        languages=("vi",),
        create_time=now,
    )
    return EchoEngine(SETTINGS, conversation)


async def hear(echo: EchoEngine, pcm: bytes) -> None:
    for at in range(0, len(pcm), PIECE):
        await echo.hear(pcm[at : at + PIECE])


async def told(echo: EchoEngine) -> list[SpeechEvent]:
    """What it told since it was last asked."""
    events: list[SpeechEvent] = []
    async with aclosing(echo.events()) as told:
        while True:
            try:
                events.append(await asyncio.wait_for(anext(told), 0.05))
            except TimeoutError:
                return events


async def test_a_speech_is_said_back_without_the_silence_that_ends_it() -> None:
    echo = engine()
    await hear(echo, silence(0.5) + tone(1) + silence(0.5))
    assert await told(echo) == [SpeechStarted()]
    await hear(echo, silence(0.5))
    ended, heard, voice, finished = await told(echo)
    assert (ended, heard, finished) == (SpeechEnded(), NO_WORDS, Finished())
    assert isinstance(voice, Voice)
    assert voice.pcm == tone(1)
    # And the next.
    await hear(echo, tone(0.5) + silence(1))
    assert [type(each) for each in await told(echo)] == [
        SpeechStarted,
        SpeechEnded,
        Heard,
        Voice,
        Finished,
    ]


async def test_a_pause_is_part_of_a_speech() -> None:
    echo = engine()
    speech = tone(0.5) + silence(0.4) + tone(0.5)
    await hear(echo, speech + silence(1))
    assert await told(echo) == [
        SpeechStarted(),
        SpeechEnded(),
        NO_WORDS,
        Voice(speech),
        Finished(),
    ]


async def test_a_noise_is_answered_nothing() -> None:
    echo = engine()
    await hear(echo, tone(0.2) + silence(1))
    assert await told(echo) == [SpeechStarted(), SpeechEnded(), NO_WORDS, Finished()]


async def test_a_quiet_room_is_no_speech() -> None:
    echo = engine()
    # A hum below the level: 100 of 32,768 is 0.3 %.
    await hear(echo, b"\x64\x00\x9c\xff" * RATE)
    await hear(echo, b"")
    assert await told(echo) == []


async def test_the_end_of_a_long_speech_is_said_back() -> None:
    echo = engine()
    await hear(echo, tone(1) + silence(0.5) + tone(2.5) + silence(1))
    [voice] = [each for each in await told(echo) if isinstance(each, Voice)]
    assert len(voice.pcm) == pytest.approx(2 * RATE * 2, abs=PIECE)
    assert loud(voice.pcm) == pytest.approx(2, abs=0.1)


@pytest.mark.parametrize(("cut", "ends"), [("interrupt", []), ("drop", [Finished()])])
async def test_an_answer_cut_short_is_told_no_more(cut: str, ends: list[SpeechEvent]) -> None:
    """But for its end, of a speech that is dropped: it may be of the answer to one before."""
    echo = engine()
    await hear(echo, tone(1) + silence(1))
    if cut == "interrupt":
        await echo.interrupt(0.2)
    else:
        await echo.drop()
    # Of the speech it still tells, which was heard whatever its answer became.
    assert await told(echo) == [SpeechStarted(), SpeechEnded(), NO_WORDS, *ends]
    await hear(echo, tone(1) + silence(1))
    assert Voice(tone(1)) in await told(echo)


async def test_its_answers_are_waited_for_as_its_settings_say() -> None:
    assert engine().answer_wait == 1.5

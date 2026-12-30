# SPDX-License-Identifier: MIT
"""The Gemini engine, over a Live API of the tests' own (tests/gemini.py): what it makes of the
model's messages, in the orders that they come in, and how a conversation outlives its sessions
(docs/decisions/0017-voice-models.md, docs/decisions/0033-the-cloud-s-own-engine-over-gemini-
live.md)."""

import asyncio
import random
import re
import tomllib
import traceback
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from gemini import (
    HANGS,
    SOON,
    WORDS,
    Brief,
    LiveApi,
    Session,
    activity,
    called,
    content,
    ended,
    ended_waiting,
    leaves,
    live_api,
    resumes,
    said,
    used,
    voice,
    waits,
    wrote,
)
from google.genai.client import AsyncClient
from pydantic import ValidationError

from ai_cloud.conversation import agent
from ai_cloud.conversation.adapters.echo import EchoEngine
from ai_cloud.conversation.adapters.gemini import GeminiEngine, GeminiFailed
from ai_cloud.conversation.domain.budget import Kind, Use
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import (
    Finished,
    Goodbye,
    Heard,
    LimitReached,
    Said,
    SpeechEnded,
    SpeechEvent,
    SpeechStarted,
    Stopped,
    ToolCalled,
    Voice,
    Waits,
)
from ai_cloud.conversation.settings import GeminiSettings

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parents[2]
SHIPPED = tomllib.loads((ROOT / "config" / "base.toml").read_text("utf-8"))["conversation"][
    "gemini"
]
KEY = "a-key-of-the-tests"
# Every byte, as sound has them.
PCM = bytes(range(256)) * 10
SPEECH = (activity("START"), activity("END"))
STARTED, ENDED = SpeechStarted(), SpeechEnded()
MODEL = "gemini-4-live"
TRANSCRIBER = "gemini-transcribe-live-1"
STOP = {"clientContent": {"turnComplete": False}}
# The loop's own, though a test has the engine's pauses take no time.
SLEEP = asyncio.sleep
# What Google closes an open session with as a quota runs out, at most 123 bytes of it (RFC 6455,
# 5.5): as its reference has it, and as its developers' forum shows it (threads 184631, 177118 and
# 61037, read 2026-12-30).
QUOTAS = [
    "429 RESOURCE_EXHAUSTED",
    "Resource has been exhausted (e.g. check quota).",
    "You exceeded your current quota, please check your plan and billing details. For more",
    "RESOURCE_EXHAUSTED: Maximum concurrent se",
]


def asked(*lines: tuple[str, str]) -> dict[str, Any]:
    """A session told ``lines``, each with its role."""
    turns = [{"role": role, "parts": [{"text": text}]} for role, text in lines]
    return {"clientContent": {"turns": turns, "turnComplete": True}}


class Talk:
    """A conversation that the engine holds, and what it told of it, and of its ``uses``."""

    def __init__(self, api: LiveApi, engine: GeminiEngine, uses: list[Use]) -> None:
        self.api = api
        self.engine = engine
        self.uses = uses
        self.events: asyncio.Queue[SpeechEvent] = asyncio.Queue()
        self.listening = asyncio.create_task(self._listen())
        # Clear while its agent is behind with what it told.
        self.reading = asyncio.Event()
        self.reading.set()
        self._marks = 0

    async def _listen(self) -> None:
        async for event in self.engine.events():
            self.events.put_nowait(event)
            await self.reading.wait()

    def took(self, *, estimated: bool = False) -> list[tuple[str, dict[Kind, int]]]:
        """The model of each use, and what Google counted of it, or what the engine estimated."""
        assert all(each.provider == "google" for each in self.uses)
        return [
            (each.model, {kind: units for kind, units in each.units.items() if units})
            for each in self.uses
            if each.estimated is estimated
        ]

    async def hears(self, session: Session, seconds: float) -> None:
        """The person makes a sound of ``seconds``, which ``session`` was given."""
        sound = b"\1\0" * round(seconds * self.engine.hearing_rate)
        before = session.sound
        await self.engine.hear(sound)
        await session.heard(before + sound)

    async def next(self) -> SpeechEvent:
        async with asyncio.timeout(SOON):
            return await self.events.get()

    async def nexts(self, count: int) -> list[SpeechEvent]:
        return [await self.next() for _ in range(count)]

    async def failed(self) -> GeminiFailed:
        """What the conversation fails with."""
        with pytest.raises(GeminiFailed) as failed:
            await asyncio.wait_for(self.listening, SOON)
        return failed.value

    async def after(self, session: Session, *messages: dict[str, Any]) -> list[SpeechEvent]:
        """What the engine tells once the model said ``messages``, all of them read."""
        self._marks += 1
        mark = f"mark-{self._marks}"
        await session.say(*messages, wrote("", languageCode=mark))
        events = []
        while (event := await self.next()) != Heard("", language=mark):
            events.append(event)
        return events


@pytest.fixture
async def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LiveApi]:
    async with live_api(tmp_path) as (api, certificate):
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        yield api


def conversation(*languages: str, time_zone: str = "Asia/Ho_Chi_Minh") -> Conversation:
    now = datetime.now(UTC)
    return Conversation(
        id=uuid.uuid7(),
        home_id=uuid.uuid7(),
        device_id=uuid.uuid7(),
        registered=now,
        trigger="wake_word",
        battery=None,
        charging=None,
        time_zone=time_zone,
        languages=languages or ("vi", "en"),
        create_time=now,
    )


@asynccontextmanager
async def talk(
    api: LiveApi, *languages: str, time_zone: str = "Asia/Ho_Chi_Minh", **changes: Any
) -> AsyncIterator[Talk]:
    """A conversation with the engine as shipped, but for ``changes``, with no wait between two
    sessions, and hardly any for the count of the turn that it leaves."""
    settings = GeminiSettings.model_validate(
        {**SHIPPED, "url": api.url, "retry_delay": 0, "count_timeout": 0.01} | changes
    )
    uses: list[Use] = []
    held = conversation(*languages, time_zone=time_zone)
    talk = Talk(api, GeminiEngine(settings, KEY, held, uses.append), uses)
    try:
        yield talk
    finally:
        async with asyncio.timeout(SOON):
            await talk.engine.aclose()
        talk.listening.cancel()
        await asyncio.gather(talk.listening, return_exceptions=True)


# Which engine holds a conversation.


@pytest.mark.parametrize(("key", "engine"), [(None, EchoEngine), (KEY, GeminiEngine)])
async def test_the_model_holds_the_conversations_once_it_has_its_key(
    make_settings: Any, key: str | None, engine: type
) -> None:
    engines = agent._engines(make_settings().conversation, key)
    holds = engines(conversation(), lambda _: None)
    try:
        assert type(holds) is engine
    finally:
        await holds.aclose()


# What a session opens with.


async def test_a_session_opens_as_configured_with_the_key_in_its_header(api: LiveApi) -> None:
    async with talk(api, "vi-VN", "en"):
        session = await api.session()
        setup = session.setup
        assert session.key == KEY
    assert setup["generationConfig"] == {
        "responseModalities": ["AUDIO"],
        "speechConfig": {
            "languageCode": "vi",
            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Zephyr"}},
        },
    }
    assert setup["realtimeInputConfig"] == {
        "automaticActivityDetection": {"silenceDurationMs": 800}
    }
    assert setup["inputAudioTranscription"] == setup["outputAudioTranscription"] == {}
    # What a turn takes is bound so, too.
    assert setup["contextWindowCompression"] == {
        "triggerTokens": 25_000,
        "slidingWindow": {"targetTokens": 8_000},
    }
    assert setup["sessionResumption"] == {}
    assert "historyConfig" not in setup
    (told,) = setup["systemInstruction"]["parts"]
    # The languages in their owner's order, and the time at the device.
    assert "by default: vi-VN, en." in told["text"]
    assert "Asia/Ho_Chi_Minh" in told["text"]
    ((tool,),) = [each["functionDeclarations"] for each in setup["tools"]]
    assert (tool["name"], tool["behavior"]) == ("end_conversation", "BLOCKING")


async def test_the_environment_sends_the_key_nowhere_else(
    api: LiveApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "true")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://elsewhere.invalid")
    monkeypatch.setenv("GOOGLE_API_KEY", "another-key")
    async with talk(api):
        assert (await api.session()).key == KEY


async def test_the_time_that_it_is_told_is_the_devices(api: LiveApi) -> None:
    """Two places 25 hours apart, which have no day in common."""
    days = []
    for time_zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):
        async with talk(api, time_zone=time_zone):
            (told,) = (await api.session()).setup["systemInstruction"]["parts"]
        days += re.findall(r"\d{4}-\d\d-\d\d", told["text"])
    assert len(days) == len(set(days)) == 2


async def test_the_engine_lets_go_of_googles_client(
    api: LiveApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = []
    aclose = AsyncClient.aclose

    async def spied(client: AsyncClient) -> None:
        closed.append(client)
        await aclose(client)

    monkeypatch.setattr(AsyncClient, "aclose", spied)
    async with talk(api):
        await api.session()
        assert closed == []
    assert len(closed) == 1


def test_the_key_goes_over_tls_alone() -> None:
    with pytest.raises(ValidationError, match="url"):
        GeminiSettings.model_validate({**SHIPPED, "url": "http://127.0.0.1:8080"})


async def test_a_language_that_google_has_no_code_for_is_left_to_the_model(api: LiveApi) -> None:
    async with talk(api, "tlh"):
        setup = (await api.session()).setup
    assert "languageCode" not in setup["generationConfig"]["speechConfig"]


@pytest.mark.parametrize("time_zone", ["Mars/Phobos", "America", "UTC+7", "../secret"])
async def test_a_time_zone_that_the_cloud_does_not_know_ends_no_conversation(
    api: LiveApi, caplog: pytest.LogCaptureFixture, time_zone: str
) -> None:
    async with talk(api, time_zone=time_zone):
        (told,) = (await api.session()).setup["systemInstruction"]["parts"]
    assert ", UTC" in told["text"]
    [record] = [each for each in caplog.records if each.name.startswith("ai_cloud")]
    assert "does not know" in record.getMessage()
    assert time_zone not in f"{told} {record.__dict__}"


def test_the_instructions_name_only_what_there_is() -> None:
    for wrong in ("{languages} {home}", "{", "{0}"):
        with pytest.raises(ValidationError, match="may name"):
            GeminiSettings.model_validate({**SHIPPED, "instructions": wrong})


# What its models take (docs/decisions/0034-metering-and-the-daily-budget.md, decision 1).


async def test_a_turn_is_counted_once_by_what_its_end_says(api: LiveApi) -> None:
    """Google counts a turn whole each time that it tells of it, and the next turn anew, with all
    that the session still holds."""
    async with talk(api) as conversation:
        session = await api.session()
        heard = used(voice(PCM), promptTokensDetails={"AUDIO": 100}, promptTokenCount=100)
        await conversation.after(session, *SPEECH, heard, heard)
        assert conversation.uses == []
        last = {"promptTokenCount": 100, "promptTokensDetails": {"AUDIO": 100}}
        answer = {"responseTokenCount": 30, "responseTokensDetails": {"AUDIO": 30}}
        await conversation.after(session, used(ended(), **last, **answer))
        first = (MODEL, {Kind.INPUT_AUDIO: 100, Kind.OUTPUT_AUDIO: 30})
        assert conversation.took() == [first]
        grown = {"promptTokenCount": 180, "promptTokensDetails": {"AUDIO": 180}}
        await conversation.after(session, *SPEECH, voice(PCM), used(ended(), **grown))
        assert conversation.took() == [first, (MODEL, {Kind.INPUT_AUDIO: 180})]
    assert len(conversation.uses) == 2


@pytest.mark.parametrize(
    "last",
    [(content(interrupted=True), ended()), (ended("IN_PROGRESS"),), (ended_waiting(),)],
    ids=["interrupted", "a turn of a longer answer", "it waits"],
)
async def test_a_turn_that_ends_otherwise_is_counted_too(
    api: LiveApi, last: tuple[dict[str, Any], ...]
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        *before, end = last
        await conversation.after(session, *SPEECH, voice(PCM), *before)
        await conversation.after(session, used(end, responseTokenCount=9))
        assert conversation.took() == [(MODEL, {Kind.OUTPUT_OTHER: 9})]


@pytest.mark.parametrize("ends", ["lost", "over"])
async def test_a_turn_that_never_ended_counts_as_far_as_it_was_told(
    api: LiveApi, ends: str
) -> None:
    """As its session is lost, or as the conversation is over: once."""
    async with talk(api) as conversation:
        session = await api.session()
        for tokens in (5, 7):
            await conversation.after(session, used(voice(PCM), responseTokenCount=tokens))
        assert conversation.uses == []
        if ends == "lost":
            session.break_off()
            await api.session()
            assert len(conversation.uses) == 1
    assert conversation.took() == [(MODEL, {Kind.OUTPUT_OTHER: 7})]


# What Google never counts is estimated: 25 tokens for a second of sound.

# What a turn took, by its last count; and what the next was given, at least: that and its answer.
COUNT = {
    "promptTokensDetails": {"TEXT": 300, "AUDIO": 1000},
    "promptTokenCount": 1310,
    "responseTokensDetails": {"TEXT": 2, "AUDIO": 200},
    "responseTokenCount": 205,
    "thoughtsTokenCount": 30,
}
BEFORE = {
    Kind.INPUT_TEXT: 302,
    Kind.INPUT_AUDIO: 1200,
    Kind.INPUT_OTHER: 13,
    Kind.THOUGHTS: 30,
}
INSTRUCTIONS = {Kind.INPUT_TEXT: len(SHIPPED["instructions"])}
GOODBYE = (*SPEECH, called("end_conversation"))


def spoken(seconds: float) -> dict[str, Any]:
    """The model says ``seconds`` of voice."""
    return voice(b"\1\0" * round(seconds * 24_000))


@pytest.mark.parametrize(
    "cut",
    [GOODBYE, (*SPEECH, voice(PCM)), SPEECH, (activity("START"),)],
    ids=["goodbye", "answer", "judged", "speech"],
)
async def test_the_turn_under_way_is_stopped_for_its_count_as_the_conversation_ends(
    api: LiveApi, cut: tuple[dict[str, Any], ...]
) -> None:
    """Google counts a turn as it ends alone, and a goodbye's never does: the model waits for a
    result. The count comes a while after the stop, once."""
    async with talk(api, count_timeout=SOON) as conversation:
        session = await api.session()
        await conversation.after(session, *cut)
        closing = asyncio.create_task(conversation.engine.aclose())
        assert await session.told() == STOP
        await session.say(content(interrupted=True))
        await asyncio.sleep(0.1)
        assert not closing.done() and conversation.uses == []
        await session.say(used(ended(), responseTokenCount=9))
        async with asyncio.timeout(1):
            await closing
    assert conversation.took() == [(MODEL, {Kind.OUTPUT_OTHER: 9})]
    assert conversation.took(estimated=True) == []


@pytest.mark.parametrize("more", [voice(PCM), called("end_conversation")], ids=["voice", "call"])
async def test_what_the_model_does_unasked_is_a_turn_to_be_counted_too(
    api: LiveApi, more: dict[str, Any]
) -> None:
    async with talk(api, count_timeout=SOON) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), used(ended(), **COUNT), more)
        closing = asyncio.create_task(conversation.engine.aclose())
        assert await session.told() == STOP
        await session.say(used(ended(), responseTokenCount=9))
        await closing
    assert conversation.took()[1:] == [(MODEL, {Kind.OUTPUT_OTHER: 9})]
    assert conversation.took(estimated=True) == []


async def test_a_conversation_that_ends_between_two_turns_is_let_go_of_at_once(
    api: LiveApi,
) -> None:
    async with talk(api, count_timeout=60) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), used(ended(), **COUNT))
        async with asyncio.timeout(1):
            await conversation.engine.aclose()
        assert session.told_nothing
    assert conversation.took(estimated=True) == []


async def test_what_comes_with_the_end_of_a_turn_is_of_that_turn(api: LiveApi) -> None:
    """The reference lets one message hold the last of the voice, the end and the count."""
    async with talk(api, count_timeout=60) as conversation:
        session = await api.session()
        last = content(**voice(PCM)["serverContent"], **ended()["serverContent"])
        await conversation.after(session, *SPEECH, voice(PCM), used(last, **COUNT))
        async with asyncio.timeout(1):
            await conversation.engine.aclose()
        assert session.told_nothing
    assert len(conversation.took()) == 1 and conversation.took(estimated=True) == []


async def test_the_voice_that_comes_with_the_end_of_a_turn_is_in_no_later_estimate(
    api: LiveApi,
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        last = content(**spoken(3)["serverContent"], **ended()["serverContent"])
        await conversation.after(session, *SPEECH, used(last, **COUNT))
        await conversation.after(session, *SPEECH, spoken(1))
        await conversation.engine.aclose()
    assert len(conversation.took()) == 1
    [(_, estimate)] = conversation.took(estimated=True)
    assert estimate[Kind.OUTPUT_AUDIO] == 25


async def test_a_turn_that_google_does_not_end_is_estimated_once_its_time_is_over(
    api: LiveApi,
) -> None:
    async with talk(api, count_timeout=0.3) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), used(ended(), **COUNT))
        await conversation.after(session, activity("START"))
        await conversation.hears(session, 2)
        await conversation.after(session, activity("END"), spoken(3), spoken(1))
        begun = asyncio.get_running_loop().time()
        await conversation.engine.aclose()
        assert 0.3 <= asyncio.get_running_loop().time() - begun < SOON
    assert len(conversation.took()) == 1
    assert conversation.took(estimated=True) == [
        (MODEL, BEFORE | {Kind.INPUT_AUDIO: 1200 + 50, Kind.OUTPUT_AUDIO: 100})
    ]


async def test_an_engine_that_is_told_to_make_haste_estimates_the_turn(api: LiveApi) -> None:
    """As the process stops, or past engine_timeout: before it lets the conversation go."""
    async with talk(api, count_timeout=60) as conversation:
        await conversation.after(await api.session(), *SPEECH, spoken(1))
        closing = asyncio.create_task(conversation.engine.aclose())
        await asyncio.sleep(0.1)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert conversation.took(estimated=True) == [
            (MODEL, INSTRUCTIONS | {Kind.OUTPUT_AUDIO: 25})
        ]


async def test_a_turn_whose_session_is_lost_is_estimated_and_the_next_from_it(
    api: LiveApi,
) -> None:
    """The next session is asked what the lost one was judging: another turn, whose own count
    is Google's again, or none."""
    async with talk(api, attempts=4) as conversation:
        first = await api.session()
        await conversation.hears(first, 1)
        await conversation.after(first, *SPEECH, wrote("mấy giờ"))
        first.break_off()
        second = await api.session()
        assert await second.told() == asked(("user", "mấy giờ"))
        assert conversation.took(estimated=True) == [(MODEL, INSTRUCTIONS | {Kind.INPUT_AUDIO: 25})]
        second.break_off()
        third = await api.session()
        await third.told()
        assert conversation.took(estimated=True)[1:] == conversation.took(estimated=True)[:1]
        await conversation.after(third, voice(PCM), used(ended(), **COUNT))
        third.break_off()
        await api.session()
    # Nothing was under way in the third, nor in the last.
    assert len(conversation.took()) == 1 and len(conversation.uses) == 3


async def test_a_turn_that_ends_with_no_count_is_estimated(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, spoken(1), ended())
        turn = (MODEL, INSTRUCTIONS | {Kind.OUTPUT_AUDIO: 25})
        assert conversation.took(estimated=True) == [turn]
        # An end of no turn is none.
        await conversation.after(session, ended())
        assert conversation.took(estimated=True) == [turn]
    assert conversation.took() == []


async def test_what_is_said_over_an_answer_is_of_the_turn_after(api: LiveApi) -> None:
    """Its count comes once the person speaks already, and nothing of what they said in it."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, spoken(1), activity("START"))
        await conversation.hears(session, 1)
        cut = [content(interrupted=True), used(ended(), **COUNT)]
        await conversation.after(session, *cut)
        await conversation.hears(session, 1)
    assert conversation.took(estimated=True) == [(MODEL, BEFORE | {Kind.INPUT_AUDIO: 1200 + 50})]


async def test_the_turns_of_a_longer_answer_are_each_counted(api: LiveApi) -> None:
    """The next is under way as one says that more follows."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.after(session, used(ended("IN_PROGRESS"), **COUNT))
    assert conversation.took(estimated=True) == [(MODEL, BEFORE)]


async def test_a_speech_that_the_model_is_given_is_a_turn_from_its_beginning(
    api: LiveApi,
) -> None:
    """By the manual detection, in each session that is given a part of it. What the transcriber
    takes is not estimated."""
    async with manual(api) as (conversation, model, ears):
        await ears.say(interim("mấy giờ"))
        assert await conversation.next() == STARTED
        await model.told()
        model.break_off()
        second = await api.session()
        assert await second.told() == {"realtimeInput": {"activityStart": {}}}
        assert conversation.took(estimated=True) == [(MODEL, INSTRUCTIONS)]
    assert conversation.took(estimated=True) == [(MODEL, INSTRUCTIONS)] * 2


async def test_what_a_turn_took_is_told_by_how_google_charges_for_it(api: LiveApi) -> None:
    """What its tools gave the model is of its prompt, and what Google does not break down is of
    neither text nor sound. What it kept from before is of the prompt already."""
    async with talk(api) as conversation:
        end = used(
            ended(),
            promptTokenCount=120,
            promptTokensDetails={"TEXT": 50, "AUDIO": 60},
            cachedContentTokenCount=40,
            cacheTokensDetails={"AUDIO": 40},
            toolUsePromptTokenCount=10,
            toolUsePromptTokensDetails={"TEXT": 8},
            responseTokenCount=40,
            responseTokensDetails={"TEXT": 5, "AUDIO": 32},
            thoughtsTokenCount=7,
            totalTokenCount=177,
        )
        await conversation.after(await api.session(), end)
        assert conversation.took() == [
            (
                MODEL,
                {
                    Kind.INPUT_TEXT: 58,
                    Kind.INPUT_AUDIO: 60,
                    Kind.INPUT_OTHER: 12,
                    Kind.OUTPUT_TEXT: 5,
                    Kind.OUTPUT_AUDIO: 32,
                    Kind.OUTPUT_OTHER: 3,
                    Kind.THOUGHTS: 7,
                },
            )
        ]


async def test_a_breakdown_without_its_sum_is_counted_as_it_is(api: LiveApi) -> None:
    """And takes nothing off what another turn is counted for."""
    async with talk(api) as conversation:
        end = used(ended(), promptTokensDetails={"TEXT": 50, "AUDIO": 60})
        await conversation.after(await api.session(), end)
        assert conversation.took() == [(MODEL, {Kind.INPUT_TEXT: 50, Kind.INPUT_AUDIO: 60})]


async def test_the_transcriber_s_use_is_its_own(api: LiveApi) -> None:
    async with manual(api) as (conversation, model, ears):
        heard = content(inputTranscription={"text": "mấy giờ"}, turnComplete=True)
        await ears.say(used(heard, promptTokensDetails={"AUDIO": 50}, promptTokenCount=50))
        assert await conversation.nexts(3) == [STARTED, Heard("mấy giờ", final=True), ENDED]
        await conversation.after(model, used(ended(), responseTokenCount=3))
        assert conversation.took() == [
            (TRANSCRIBER, {Kind.INPUT_AUDIO: 50}),
            (MODEL, {Kind.OUTPUT_OTHER: 3}),
        ]


# A speech and its answer, the model finding where the speech is.


async def test_a_speech_is_heard_and_answered(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.engine.hear(PCM)
        await conversation.engine.hear(PCM)
        await session.heard(PCM + PCM)
        heard = await conversation.after(
            session,
            activity("START"),
            wrote("mấy giờ", languageCode="vi"),
            activity("END"),
            wrote(" rồi", finished=True),
        )
        assert heard == [
            STARTED,
            Heard("mấy giờ", language="vi"),
            ENDED,
            Heard(" rồi", final=True),
        ]
        answered = await conversation.after(
            session, voice(PCM), said("Mười giờ."), content(generationComplete=True), ended()
        )
        assert answered == [Voice(PCM), Said("Mười giờ."), Finished()]


@pytest.mark.parametrize("status", ["IDLE", "REQUIRES_ACTION", None])
async def test_a_turn_ends_once_the_model_has_no_more_of_it(
    api: LiveApi, status: str | None
) -> None:
    """ADR-0017, d3: a turnComplete with IN_PROGRESS ends nothing, and that alone: REQUIRES_ACTION
    is an older IDLE (google-genai, InteractionStatus)."""
    async with talk(api) as conversation:
        session = await api.session()
        for said_first in ([voice(PCM)], []):
            await conversation.after(session, *SPEECH, *said_first)
            assert await conversation.after(session, ended("IN_PROGRESS")) == []
            assert await conversation.after(session, ended(status)) == [Finished()]


async def test_a_piece_of_voice_that_ends_within_a_sample_waits_for_the_rest(api: LiveApi) -> None:
    """The room takes whole samples alone."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH)
        assert await conversation.after(
            session, voice(PCM[:3]), voice(PCM[3:4]), voice(PCM[4:5]), voice(PCM[5:11]), ended()
        ) == [Voice(PCM[:2]), Voice(PCM[2:4]), Voice(PCM[4:10]), Finished()]
        # What was left is none of the next answer's.
        await conversation.after(session, *SPEECH)
        assert await conversation.after(session, voice(PCM)) == [Voice(PCM)]


async def test_a_model_that_tells_of_no_speech_is_warned_of_once(
    api: LiveApi, caplog: pytest.LogCaptureFixture
) -> None:
    """No turn is told to the device then, and nothing else would say why."""
    async with talk(api) as conversation:
        session = await api.session()
        for _ in range(2):
            assert await conversation.after(session, voice(PCM), ended()) == [
                Voice(PCM),
                Finished(),
            ]
    [record] = [each for each in caplog.records if each.name.startswith("ai_cloud")]
    assert "tells of no speech" in record.getMessage()
    caplog.clear()
    async with talk(api) as conversation:
        await conversation.after(await api.session(), *SPEECH, voice(PCM), ended())
    assert [each for each in caplog.records if each.name.startswith("ai_cloud")] == []


async def test_a_model_that_says_nothing_judged_the_speech(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        assert await conversation.after(session, *SPEECH, ended(), wrote("và bây giờ")) == [
            STARTED,
            ENDED,
            Finished(),
            Heard("và bây giờ"),
        ]
        # What the agent then drops was over already: the model is told nothing.
        await conversation.engine.drop()
        await conversation.engine.hear(PCM)
        await session.heard(PCM)
        assert session.told_nothing


async def test_a_speech_is_over_once_the_model_answers_it(api: LiveApi) -> None:
    """Its messages come in no order: the speech's end can come after the answer's start."""
    async with talk(api) as conversation:
        session = await api.session()
        assert await conversation.after(session, activity("START"), voice(PCM)) == [
            STARTED,
            ENDED,
            Voice(PCM),
        ]
        assert await conversation.after(session, activity("END"), ended()) == [Finished()]


# What the model can say of a speech that it does not answer, and what the engine tells of it.
VERDICTS = {
    "a silence": ([ended()], [Finished()]),
    "a wait": ([waits()], [Waits()]),
    "a reason": ([ended(turnCompleteReason="NEED_MORE_INPUT")], [Waits()]),
    "both in one": ([ended_waiting()], [Waits()]),
    "the wait, then the end": ([waits(), ended()], [Waits()]),
    "the end, then the wait": ([ended(), waits()], [Finished(), Waits()]),
}


@pytest.mark.parametrize("before", [[], [voice(PCM), content(interrupted=True)]])
@pytest.mark.parametrize("verdict", VERDICTS)
async def test_what_the_model_says_of_a_speech_is_of_no_other(
    api: LiveApi, verdict: str, before: list[dict[str, Any]]
) -> None:
    """Nothing says in which order its messages come, nor that the person waits for them: wherever
    they go on, what comes as they speak ends nothing of what they say."""
    messages, told = VERDICTS[verdict]
    async with talk(api) as conversation:
        session = await api.session()
        for early in range(len(messages) + 1):
            # The speech before was answered, and that answer stopped; or it was not.
            await conversation.after(session, *SPEECH, *before)
            heard = await conversation.after(session, *messages[:early])
            if not before:
                assert heard == told[:early]
            assert await conversation.after(session, activity("START"), *messages[early:]) == [
                STARTED
            ]
            assert await conversation.after(session, activity("END"), wrote("đèn")) == [
                ENDED,
                Heard("đèn"),
            ]
            assert session.told_nothing
            # Its own verdict, and its own answer.
            assert await conversation.after(session, voice(PCM), ended()) == [
                Voice(PCM),
                Finished(),
            ]
            await conversation.after(session, *SPEECH)
            assert await conversation.after(session, *messages) == told


async def test_the_last_words_of_an_answer_that_ended_begin_no_other(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, wrote("mấy giờ"), voice(PCM), said("Mười"))
        assert await conversation.after(session, ended(), said(" giờ")) == [Finished()]
        # Nor do they end or take the person's next turn, as they speak or once they have.
        assert await conversation.after(session, activity("START"), said(".")) == [STARTED]
        assert await conversation.after(session, wrote("cảm ơn"), activity("END")) == [
            Heard("cảm ơn"),
            ENDED,
        ]
        assert await conversation.after(session, said(" Chào"), ended()) == [Finished()]
        # The words of an answer that come before its voice are its own.
        await conversation.after(session, *SPEECH, wrote("bật đèn"))
        assert await conversation.after(session, said("Đã "), said("bật"), voice(PCM)) == [
            Said("Đã bật"),
            Voice(PCM),
        ]
        await conversation.after(session, said("."), ended())
        session.break_off()
        assert await (await api.session()).told() == asked(
            ("user", "mấy giờ"),
            ("model", "Mười giờ. Chào"),
            ("user", "cảm ơn"),
            ("user", "bật đèn"),
            ("model", "Đã bật."),
        )


async def test_words_with_no_voice_are_of_no_later_answer(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        # The person went on, or the session was lost, before any voice came.
        await conversation.after(session, *SPEECH, said("Vâng"))
        assert await conversation.after(session, *SPEECH, voice(PCM), ended()) == [
            STARTED,
            ENDED,
            Voice(PCM),
            Finished(),
        ]
        await conversation.after(session, *SPEECH, wrote("mấy giờ"), said("Mười"))
        session.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        session = await api.session()
        assert await conversation.next() == ENDED
        assert await conversation.after(session, voice(PCM), said("Một"), ended()) == [
            Voice(PCM),
            Said("Một"),
            Finished(),
        ]
        # The end of a turn, told twice, keeps them once.
        await conversation.after(session, *SPEECH, wrote("à"), said(" giờ."), ended(), waits())
        session.break_off()
        assert await (await api.session()).told() == asked(
            ("user", "mấy giờ"), ("model", "Một giờ."), ("user", "à")
        )


# A person who speaks again, and turns that were dropped.


async def test_nothing_comes_of_a_speech_that_the_person_went_on_from(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH)
        assert await conversation.after(session, activity("START"), voice(PCM), said("Vâng")) == [
            STARTED
        ]
        # It stops, says so, and ends that turn, which says nothing of the new speech.
        assert await conversation.after(session, content(interrupted=True), ended()) == []
        assert await conversation.after(session, activity("END"), voice(PCM), ended()) == [
            ENDED,
            Voice(PCM),
            Finished(),
        ]


async def test_a_speech_over_an_answer_stops_it(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        # The answer goes on until the model stops it.
        assert await conversation.after(session, activity("START"), voice(PCM)) == [
            STARTED,
            Voice(PCM),
        ]
        stopped = await conversation.after(session, content(interrupted=True))
        assert stopped == [Stopped()]
        # The end of what it stopped, though the next speech is over by then.
        assert await conversation.after(session, activity("END"), ended()) == [ENDED]
        assert await conversation.after(session, ended()) == [Finished()]


@pytest.mark.parametrize("first", [activity("START"), content(interrupted=True)])
async def test_the_rest_of_a_stopped_answer_is_none_to_what_the_person_says(
    api: LiveApi, first: dict[str, Any]
) -> None:
    """Google says that they speak before it says that it stops, or after."""
    both = [activity("START"), content(interrupted=True)]
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        told = await conversation.after(session, first, both[first == both[0]])
        assert sorted(map(repr, told)) == sorted(map(repr, [STARTED, Stopped()]))
        assert await conversation.after(session, voice(PCM), said("Vâng"), ended()) == []
        assert await conversation.after(session, activity("END"), voice(PCM)) == [ENDED, Voice(PCM)]


async def test_an_answer_that_stops_once_the_next_speech_ended_mutes_nothing(
    api: LiveApi,
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), *SPEECH)
        assert await conversation.after(session, content(interrupted=True), voice(PCM)) == [
            Stopped(),
            Voice(PCM),
        ]


@pytest.mark.parametrize("status", ["IDLE", "IN_PROGRESS", "REQUIRES_ACTION", None])
async def test_any_end_of_a_stopped_answer_is_its_last(api: LiveApi, status: str | None) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        for verdict in ([ended()], [waits()]):
            await conversation.after(session, *SPEECH, voice(PCM), activity("START"))
            await conversation.after(session, content(interrupted=True), ended(status))
            told = [Finished()] if verdict == [ended()] else [Waits()]
            assert await conversation.after(session, activity("END"), *verdict) == [ENDED, *told]


async def test_the_end_of_a_stopped_answer_that_never_comes_is_not_the_next_ones(
    api: LiveApi,
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), content(interrupted=True))
        assert await conversation.after(session, *SPEECH, voice(PCM), ended()) == [
            STARTED,
            ENDED,
            Voice(PCM),
            Finished(),
        ]


async def test_a_turn_after_a_stopped_answer_can_be_dropped(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), activity("START"))
        await conversation.after(session, content(interrupted=True), ended(), activity("END"))
        await conversation.engine.drop()
        assert await session.told() == STOP
        assert await conversation.after(session, voice(PCM), ended()) == []


@pytest.mark.parametrize("stop", ["interrupt", "drop"])
async def test_what_its_agent_has_not_read_of_a_stopped_answer_is_taken_back(
    api: LiveApi, stop: str
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH)
        conversation.reading.clear()
        await session.say(voice(PCM), voice(PCM), wrote("mấy giờ"), called("lights"))
        await session.told()
        await (
            conversation.engine.interrupt(0.0)
            if stop == "interrupt"
            else conversation.engine.drop()
        )
        conversation.reading.set()
        # The first was read before.
        assert await conversation.after(session) == [Voice(PCM), Heard("mấy giờ", final=False)]


@pytest.mark.parametrize("last", [(content(interrupted=True), ended()), (ended(),)])
async def test_what_follows_the_end_of_a_stopped_answer_is_heard(
    api: LiveApi, last: tuple[dict[str, Any], ...]
) -> None:
    """Though nothing tells where the next speech ends."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.engine.interrupt(0.02)
        assert await conversation.after(session, *last) == []
        assert await conversation.after(session, activity("START"), voice(PCM)) == [
            STARTED,
            ENDED,
            Voice(PCM),
        ]


async def test_a_dropped_turn_is_stopped_and_nothing_comes_of_it(api: LiveApi) -> None:
    """ADR-0017, d3: by a client content with no turns, that asks for none."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH)
        await conversation.engine.drop()
        assert await session.told() == STOP
        assert await conversation.after(session, voice(PCM), said("Vâng"), ended()) == []
        # Nor after its end, until the person speaks again.
        assert await conversation.after(session, voice(PCM), said("Vâng")) == []
        assert await conversation.after(session, *SPEECH, voice(PCM)) == [
            STARTED,
            ENDED,
            Voice(PCM),
        ]


async def test_an_answer_that_begins_as_its_turn_is_dropped_is_stopped_too(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.engine.drop()
        assert await session.told() == STOP
        assert await conversation.after(session, voice(PCM), ended()) == []


async def test_an_answer_to_a_speech_before_outlives_a_dropped_turn(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), *SPEECH)
        await conversation.engine.drop()
        assert await conversation.after(session, voice(PCM)) == [Voice(PCM)]
        assert session.told_nothing
        # And what the model still makes of that turn is for nobody.
        assert await conversation.after(session, ended(), voice(PCM), ended()) == [Finished()]


async def test_the_end_of_an_answer_before_a_dropped_speech_is_told(api: LiveApi) -> None:
    """Its agent waits for it, and had not read it yet as it dropped the speech after it, which
    the model answered already."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), *SPEECH)
        conversation.reading.clear()
        await session.say(voice(PCM), ended(), voice(PCM), called("lights"))
        await session.told()
        await conversation.engine.drop()
        conversation.reading.set()
        # The first was read before.
        assert await conversation.after(session) == [Voice(PCM), Finished()]


async def test_the_end_of_an_answer_that_the_device_cut_short_is_not_told(api: LiveApi) -> None:
    """Its agent had not read it yet, and would take it for a silence on what the person said
    over it."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM), *SPEECH)
        conversation.reading.clear()
        await session.say(voice(PCM), ended(), voice(PCM), called("lights"))
        await session.told()
        await conversation.engine.interrupt(0.02)
        conversation.reading.set()
        # The first was read before.
        assert await conversation.after(session) == [Voice(PCM)]


async def test_a_turn_that_is_dropped_as_the_person_goes_on_takes_nothing_from_the_next(
    api: LiveApi,
) -> None:
    """Its agent had not read yet that they do."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, wrote("à"), ended())
        await conversation.after(session, activity("START"), wrote("mấy giờ"))
        await conversation.engine.drop()
        assert await conversation.after(session, activity("END"), voice(PCM), ended()) == [
            ENDED,
            Voice(PCM),
            Finished(),
        ]
        assert session.told_nothing
        session.break_off()
        assert await (await api.session()).told() == asked(("user", "mấy giờ"))


async def test_the_rest_of_an_answer_that_the_device_cut_short_is_none_to_the_next_speech(
    api: LiveApi,
) -> None:
    """Though the model has not stopped yet as the person speaks again."""
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.engine.interrupt(0.02)
        assert await conversation.after(session, activity("START"), voice(PCM)) == [STARTED]
        assert await conversation.after(session, activity("END"), voice(PCM)) == [ENDED, Voice(PCM)]


async def test_an_answer_that_the_device_cut_short_is_stopped(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.engine.interrupt(0.02)
        assert await session.told() == STOP
        assert (
            await conversation.after(session, voice(PCM), content(interrupted=True), ended()) == []
        )
        assert await conversation.after(session, *SPEECH, voice(PCM), ended()) == [
            STARTED,
            ENDED,
            Voice(PCM),
            Finished(),
        ]
        # One that the model ended already, and the device still played: it says nothing more.
        await conversation.engine.interrupt(0.02)
        await conversation.engine.hear(PCM)
        await session.heard(PCM)
        assert session.told_nothing


# Tools.


async def test_a_goodbye_ends_the_conversation(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        told = await conversation.after(session, *SPEECH, called("end_conversation"))
        assert told == [STARTED, ENDED, Goodbye()]


@pytest.mark.parametrize("silent", [False, True])
async def test_a_goodbye_of_a_dropped_turn_ends_nothing(api: LiveApi, silent: bool) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, *([ended()] if silent else []))
        await conversation.engine.drop()
        # What says nothing any more is not told to stop.
        assert silent or await session.told() == STOP
        assert await conversation.after(session, called("end_conversation")) == []
        # The model waits for a result all the same.
        (response,) = (await session.told())["toolResponse"]["functionResponses"]
        assert (response["id"], response["name"]) == ("call-1", "end_conversation")
        assert response["response"] == {"error": "not said any more"}


@pytest.mark.parametrize("answered", [True, False])
async def test_a_goodbye_to_a_speech_that_the_person_went_on_from_ends_nothing(
    api: LiveApi, answered: bool
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH, *([voice(PCM)] if answered else []))
        told = await conversation.after(session, activity("START"), called("end_conversation"))
        assert Goodbye() not in told
        (response,) = (await session.told())["toolResponse"]["functionResponses"]
        assert "error" in response["response"]
        # One of the speech that it heard whole does.
        stopped = [content(interrupted=True), ended(), activity("END")]
        told = await conversation.after(session, *stopped, called("end_conversation"))
        assert told[-1] == Goodbye()


async def test_a_tool_that_there_is_not_takes_the_turn_and_gets_an_error(api: LiveApi) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, *SPEECH)
        assert await conversation.after(session, called("lights", "call-7")) == [ToolCalled()]
        (response,) = (await session.told())["toolResponse"]["functionResponses"]
        assert response["id"] == "call-7"
        assert response["response"] == {"error": "there is no such tool"}
        assert await conversation.after(session, voice(PCM), ended()) == [Voice(PCM), Finished()]


# One session after another.


async def test_a_session_that_google_closes_is_left_for_one_that_resumes_it(api: LiveApi) -> None:
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle-1"), resumes("handle-2"))
        # Not a state that Google cannot resume.
        await conversation.after(first, resumes(""))
        await first.say(leaves(50))
        second = await api.session()
        assert second.setup["sessionResumption"] == {"handle": "handle-2"}
        assert "historyConfig" not in second.setup
        await asyncio.wait_for(first.closed.wait(), SOON)
        await conversation.engine.hear(PCM)
        await second.heard(PCM)
        assert await conversation.after(second, *SPEECH) == [STARTED, ENDED]


@pytest.mark.parametrize("last", [ended(), waits()])
async def test_a_session_is_left_between_two_answers(api: LiveApi, last: dict[str, Any]) -> None:
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"), activity("START"), leaves(50))
        assert await conversation.after(first, activity("END")) == [ENDED]
        assert await conversation.after(first, voice(PCM)) == [Voice(PCM)]
        assert api.connections == 1
        await first.say(voice(PCM), last)
        assert await conversation.next() == Voice(PCM)
        assert await conversation.next() in (Finished(), Waits())
        await api.session()


async def test_a_session_whose_turn_is_dropped_is_left_at_once(api: LiveApi) -> None:
    async with talk(api) as conversation:
        await conversation.after(await api.session(), *SPEECH, leaves(50))
        assert api.connections == 1
        await conversation.engine.drop()
        await api.session()


async def test_a_session_is_left_before_google_closes_it_whatever_is_under_way(
    api: LiveApi,
) -> None:
    async with talk(api, leave_margin=1.8) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"), *SPEECH, voice(PCM))
        begun = asyncio.get_running_loop().time()
        await first.say(leaves(2))
        # The answer ends with what it said.
        assert await conversation.next() == Finished()
        assert 0.15 < asyncio.get_running_loop().time() - begun < 2
        second = await api.session()
        assert await conversation.after(second, *SPEECH) == [STARTED, ENDED]


@pytest.mark.parametrize("handle", ["a-handle", ""])
async def test_a_lost_session_is_followed_by_one_that_hears_the_rest(
    api: LiveApi, handle: str
) -> None:
    """Their turn stays open for it: no model judged what it held."""
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes(handle), activity("START"), wrote("bật đèn"))
        first.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        await conversation.engine.hear(PCM)
        second = await api.session()
        await second.heard(PCM)
        # It is not asked before it heard the rest.
        assert handle or await second.told() == asked(("user", "bật đèn"))
        assert await conversation.after(second, *SPEECH, wrote("bếp")) == [
            STARTED,
            ENDED,
            Heard("bếp"),
        ]
        assert second.told_nothing


@pytest.mark.parametrize("handle", ["a-handle", ""])
async def test_what_a_lost_session_was_judging_the_next_is_asked(api: LiveApi, handle: str) -> None:
    """The person asked, and nobody answered: they are not to ask again."""
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, *SPEECH, wrote("chào"), voice(PCM), said("Chào."), ended())
        await conversation.after(first, resumes(handle), *SPEECH, wrote("à", finished=True))
        await conversation.after(first, *SPEECH, wrote("mấy giờ rồi", finished=True))
        first.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        second = await api.session()
        # What was said before it, unless it knows that; and the speech, which it is to answer.
        assert handle or await second.told() == asked(("user", "chào"), ("model", "Chào."))
        assert await second.told() == asked(("user", "à"), ("user", "mấy giờ rồi"))
        # Its time to answer begins again.
        assert await conversation.next() == ENDED
        assert await conversation.after(second, voice(PCM), ended()) == [Voice(PCM), Finished()]


@pytest.mark.parametrize("dropped", [True, False])
async def test_a_session_is_not_asked_what_is_no_more_or_what_nobody_wrote_down(
    api: LiveApi, dropped: bool
) -> None:
    async with talk(api, connect_timeout=1) as conversation:
        first = await api.session()
        api.refusals = [HANGS]
        await conversation.after(first, *SPEECH, wrote("mấy giờ" if dropped else " "))
        first.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        if dropped:
            await conversation.engine.drop()
        # The one that hangs is given up.
        second = await api.session()
        assert "historyConfig" not in second.setup
        assert await conversation.after(second) == []
        assert second.told_nothing


async def test_a_lost_session_is_resumed_by_its_last_state(
    api: LiveApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, *SPEECH, wrote("mấy giờ"), voice(PCM), said("Mười giờ."))
        await conversation.after(first, ended(), resumes("handle"))
        # Nor does a network that is gone for a while say anything of that state.
        loop = asyncio.get_running_loop()
        connect = loop.create_connection

        async def unreachable(*_: Any, **__: Any) -> Any:
            monkeypatch.setattr(loop, "create_connection", connect)
            raise OSError

        monkeypatch.setattr(loop, "create_connection", unreachable)
        await first.close()
        second = await api.session()
        assert loop.create_connection == connect
        assert second.setup["sessionResumption"] == {"handle": "handle"}
        # It is told nothing of what it knows.
        assert "historyConfig" not in second.setup
        assert await conversation.after(second) == []
        assert second.told_nothing


async def test_a_session_that_does_not_open_in_time_is_given_up(api: LiveApi) -> None:
    async with talk(api, connect_timeout=1) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"))
        api.refusals = [HANGS]
        first.break_off()
        second = await api.session()
        assert api.connections == 3
        # It may be that state that Google hangs on.
        assert second.setup["sessionResumption"] == {}


@pytest.mark.parametrize("code", [1000, 1007, 1008, 1011])
async def test_a_state_that_google_takes_and_then_closes_for_is_not_resumed_again(
    api: LiveApi, code: int
) -> None:
    """Such as "409 ALREADY_EXISTS" (its reference, WebSocket close codes)."""
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"), *SPEECH, wrote("chào"), voice(PCM))
        await first.close()
        second = await api.session()
        assert second.setup["sessionResumption"] == {"handle": "handle"}
        await second.close(code)
        third = await api.session()
        assert third.setup["sessionResumption"] == {}
        assert await third.told() == asked(("user", "chào"))


async def test_a_state_outlives_a_session_that_the_network_lost(api: LiveApi) -> None:
    async with talk(api, attempts=9) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"))
        first.break_off()
        second = await api.session()
        assert second.setup["sessionResumption"] == {"handle": "handle"}
        # Nor is it the state that Google closes a session for, once it went on from there.
        for went_on in (wrote("chào"), called("lights")):
            await second.say(went_on)
            assert await conversation.next() in (Heard("chào"), ToolCalled())
            await second.close()
            second = await api.session()
            assert second.setup["sessionResumption"] == {"handle": "handle"}
        second.break_off()
        assert (await api.session()).setup["sessionResumption"] == {"handle": "handle"}


@pytest.mark.parametrize("refusal", [1008, 404])
async def test_a_conversation_that_google_does_not_resume_is_told_to_the_next_session(
    api: LiveApi, refusal: int
) -> None:
    """ADR-0017, d5: what was said, its dropped turns left out."""
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("handle"))
        await conversation.after(first, activity("START"), wrote("mấy giờ"), activity("END"))
        await conversation.after(first, voice(PCM), said("Mười "), wrote(" rồi"), said("giờ."))
        await conversation.after(first, ended())
        # Two speeches with one answer, whose last words come late.
        await conversation.after(first, activity("START"), wrote("bật"), activity("END"))
        await conversation.after(first, activity("START"), wrote("bật đèn"), activity("END"))
        await conversation.after(first, voice(PCM), said("Đã"), ended(), said(" bật."))
        await conversation.after(first, activity("START"), wrote("bản tin"), activity("END"))
        await conversation.engine.drop()
        # An answer that they cut short, and one that has no words.
        await conversation.after(first, *SPEECH, wrote("cảm ơn"), voice(PCM), said("Không"))
        await conversation.engine.interrupt(0.02)
        await conversation.after(first, said(" có gì."), content(interrupted=True), ended())
        await conversation.after(first, *SPEECH, wrote("tắt đèn"), voice(PCM), ended())
        api.refusals = [refusal]
        await first.close()
        second = await api.session()
        assert second.setup["sessionResumption"] == {}
        assert second.setup["historyConfig"] == {"initialHistoryInClientContent": True}
        assert await second.told() == asked(
            ("user", "mấy giờ rồi"),
            ("model", "Mười giờ."),
            ("user", "bật"),
            ("user", "bật đèn"),
            ("model", "Đã bật."),
            ("user", "cảm ơn"),
            ("model", "Không"),
            ("user", "tắt đèn"),
        )
        assert await conversation.after(second, *SPEECH, voice(PCM)) == [
            STARTED,
            ENDED,
            Voice(PCM),
        ]


async def test_an_answer_that_a_lost_session_was_giving_ends(api: LiveApi) -> None:
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, *SPEECH, voice(PCM))
        first.break_off()
        assert await conversation.next() == Finished()
        second = await api.session()
        assert await conversation.after(second, *SPEECH, ended()) == [STARTED, ENDED, Finished()]


async def test_what_was_under_way_in_a_lost_session_is_not_in_the_next(api: LiveApi) -> None:
    async with talk(api, attempts=9) as conversation:
        # A speech that it judged: the next is left as soon as Google says that it closes it.
        session = await api.session()
        await conversation.after(session, *SPEECH)
        session.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        await (await api.session()).say(leaves(50))
        # And one that was not over.
        session = await api.session()
        await conversation.after(session, activity("START"))
        session.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        await (await api.session()).say(leaves(50))
        # An answer that the device cut short: the next is heard.
        session = await api.session()
        await conversation.after(session, *SPEECH, voice(PCM))
        await conversation.engine.interrupt(0.02)
        session.break_off()
        session = await api.session()
        assert await conversation.after(session, activity("START"), voice(PCM)) == [
            STARTED,
            ENDED,
            Voice(PCM),
        ]
        # An answer that the model stopped: the next one ends.
        assert await conversation.after(session, content(interrupted=True)) == [Stopped()]
        session.break_off()
        session = await api.session()
        assert await conversation.after(session, *SPEECH, ended()) == [STARTED, ENDED, Finished()]


@pytest.mark.parametrize("last", [503, 1007, 1011])
async def test_a_conversation_whose_sessions_all_fail_fails_and_says_nothing_of_it(
    api: LiveApi, caplog: pytest.LogCaptureFixture, last: int
) -> None:
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, resumes("a-handle"), *SPEECH, wrote("bí mật"))
        api.refusals = [401, last]
        await first.close(reason=WORDS)
        failed = await conversation.failed()
    assert api.connections == 3
    assert re.match(rf"(APIError|InvalidStatus) {last} \(", str(failed))
    records = [record.__dict__ for record in caplog.records if record.name.startswith("ai_cloud")]
    problems = [record["problem"] for record in records]
    assert [problem.partition(" (")[0] for problem in problems] == [
        "APIError 1011",
        "InvalidStatus 401",
    ]
    for secret in (WORDS, "a-handle", "bí mật", KEY):
        assert secret not in f"{records} {''.join(traceback.format_exception(failed))}"


@pytest.mark.parametrize("refusal", [1007, 1008, 400, 401, 403, 404])
async def test_what_google_refuses_is_not_asked_of_it_again(api: LiveApi, refusal: int) -> None:
    """A wrong key, or a setup that it does not know: "Do not retry on client errors" (its guide,
    Troubleshooting)."""
    api.refusals = [refusal]
    async with talk(api) as conversation:
        assert f" {refusal} (" in str(await conversation.failed())
    assert api.connections == 1


async def test_what_google_refuses_once_a_session_opened_is_not_asked_of_it_again(
    api: LiveApi,
) -> None:
    async with talk(api) as conversation:
        await (await api.session()).close(1008)
        assert " 1008 (" in str(await conversation.failed())
    assert api.connections == 1


async def test_a_session_that_lasted_was_not_refused(api: LiveApi) -> None:
    """Such as one that nobody spoke in for long, which Google closes."""
    async with talk(api, lasting=0) as conversation:
        first = await api.session()
        await first.say(resumes("handle"))
        await first.close(1008)
        second = await api.session()
        assert second.setup["sessionResumption"] == {"handle": "handle"}
        await second.close(1008)
        await api.session()
        assert not conversation.listening.done()


@pytest.mark.parametrize("refusal", [408, 500, 503, 1001, 1011, 1013])
async def test_what_may_pass_is_tried_again(api: LiveApi, refusal: int) -> None:
    api.refusals = [refusal, refusal]
    async with talk(api):
        await api.session()
    assert api.connections == 3


async def test_a_message_that_is_no_message_fails_the_conversation_and_is_not_told(
    api: LiveApi,
) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await session._socket.send(b"bi mat")
        failed = await conversation.failed()
    assert str(failed).startswith("ValueError (live.py:")


# How often a session is opened.


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds that each pause takes, at the most that chance gives it: none is waited."""
    pauses: list[float] = []

    async def spied(delay: float) -> None:
        # The others are of websockets' pings, every 20 seconds, and of none.
        if ours := 0 < delay < 10:
            pauses.append(delay)
        await SLEEP(0 if ours else delay)

    monkeypatch.setattr(asyncio, "sleep", spied)
    monkeypatch.setattr(random, "uniform", lambda least, most: most)
    return pauses


async def end(session: Session, how: str) -> None:
    match how:
        case "network":
            session.break_off()
        case "closed":
            await session.close()
        case "goaway":
            await session.say(leaves(50))


@pytest.mark.parametrize("how", ["network", "closed", "goaway"])
async def test_sessions_that_do_not_last_are_opened_ever_slower(
    api: LiveApi, slept: list[float], how: str
) -> None:
    """However they end, and whatever they said."""
    async with talk(api, attempts=99, retry_delay=0.5, retry_delay_max=3) as conversation:
        for _ in range(5):
            session = await api.session()
            await conversation.after(session, *SPEECH, ended())
            await end(session, how)
        await api.session()
    assert slept == [0.5, 1, 2, 3, 3]


async def test_a_pause_is_not_the_same_for_every_conversation(
    api: LiveApi, slept: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those that Google cut together do not come back together."""
    monkeypatch.setattr(random, "uniform", lambda least, most: (least + most) / 2)
    async with talk(api, attempts=99, retry_delay=1):
        for _ in range(3):
            (await api.session()).break_off()
        await api.session()
    assert slept == [0.75, 1.5, 3]


async def test_a_session_that_does_not_last_makes_up_for_none_that_failed(api: LiveApi) -> None:
    """Though each said something."""
    async with talk(api) as conversation:
        for _ in range(3):
            session = await api.session()
            await conversation.after(session, *SPEECH, ended())
            await session.close()
        assert " 1011 (" in str(await conversation.failed())
    assert api.connections == 3


async def test_a_session_that_lasted_makes_up_for_those_that_failed(
    api: LiveApi, slept: list[float]
) -> None:
    async with talk(api, attempts=2, retry_delay=0.5, lasting=0.2):
        (await api.session()).break_off()
        for _ in range(2):
            lasts = await api.session()
            await SLEEP(0.3)
            lasts.break_off()
        lasts = await api.session()
        await SLEEP(0.3)
        # One that Google closes on time is followed at once.
        await end(lasts, "goaway")
        await api.session()
    assert slept == [0.5, 0.5, 0.5]


async def test_a_server_that_answers_no_close_holds_nothing_up(api: LiveApi) -> None:
    async with talk(api, close_timeout=0.1):
        first = await api.session()
        first.deafen()
        await first.say(leaves(50))
        # websockets alone would wait 10 seconds for it.
        await api.session()


@pytest.mark.parametrize("refusal", [429, *((1011, reason) for reason in QUOTAS)])
async def test_a_quota_that_ran_out_is_told(
    api: LiveApi, refusal: int | tuple[int, str], caplog: pytest.LogCaptureFixture
) -> None:
    api.refusals = [refusal]
    async with talk(api) as conversation:
        assert await conversation.next() == LimitReached()
        # The agent ends the conversation, which has no error.
        await asyncio.sleep(0.05)
        assert not conversation.listening.done()
        assert api.connections == 1
    assert [each for each in caplog.records if each.name.startswith("ai_cloud")] == []


async def test_a_quota_that_runs_out_as_a_session_opens_is_told(api: LiveApi) -> None:
    """Before it was told what was said."""
    async with talk(api) as conversation:
        first = await api.session()
        await conversation.after(first, *SPEECH, wrote("chào"), voice(PCM), ended())
        api.refusals = [Brief(1011, QUOTAS[0])]
        first.break_off()
        assert await conversation.next() == LimitReached()


async def test_a_code_of_another_fault_is_of_no_quota(api: LiveApi) -> None:
    api.refusals = [(1008, "API key not valid: its quota project was deleted")]
    async with talk(api) as conversation:
        assert " 1008 (" in str(await conversation.failed())


@pytest.mark.parametrize("reason", QUOTAS)
async def test_a_quota_that_runs_out_in_a_session_is_told(api: LiveApi, reason: str) -> None:
    async with talk(api) as conversation:
        session = await api.session()
        await conversation.after(session, resumes("handle"), *SPEECH, voice(PCM))
        await session.close(1011, reason)
        assert await conversation.nexts(2) == [Finished(), LimitReached()]
        await asyncio.sleep(0.05)
        assert not conversation.listening.done()
        assert api.connections == 1


# The manual detection.


def interim(text: str) -> dict[str, Any]:
    return content(interimInputTranscription={"text": text})


def piece(number: int) -> bytes:
    """A tenth of a second of sound, unlike the others."""
    return bytes([number, 0]) * 1600


@asynccontextmanager
async def manual(
    api: LiveApi, *languages: str, **changes: Any
) -> AsyncIterator[tuple[Talk, Session, Session]]:
    """A conversation, its model's session, and its transcriber's."""
    async with talk(api, *languages, detection="manual", lead=0.3, **changes) as conversation:
        yield conversation, await api.session(), await api.session(TRANSCRIBER)


async def test_the_transcriber_finds_the_speech_for_the_model(api: LiveApi) -> None:
    async with manual(api, "vi-VN", "en", "vi") as (conversation, model, ears):
        assert ears.setup["generationConfig"] == {"responseModalities": ["TEXT"]}
        assert ears.setup["inputAudioTranscription"] == {"languageCodes": ["vi-VN", "en-US"]}
        assert model.setup["realtimeInputConfig"] == {
            "automaticActivityDetection": {"disabled": True}
        }
        assert "inputAudioTranscription" not in model.setup
        for number in range(1, 6):
            await conversation.engine.hear(piece(number))
        await ears.heard(b"".join(map(piece, range(1, 6))))
        assert model.told_nothing
        await ears.say(interim("mấy"), interim("mấy giờ"))
        assert await conversation.next() == STARTED
        assert await model.told() == {"realtimeInput": {"activityStart": {}}}
        # The last 0.3 seconds before its first words, and what follows.
        await conversation.engine.hear(piece(6))
        await model.heard(b"".join(map(piece, range(3, 7))))
        await ears.say(content(inputTranscription={"text": "mấy giờ rồi", "languageCode": "vi"}))
        assert await conversation.next() == Heard("mấy giờ rồi", final=True, language="vi")
        assert await conversation.next() == ENDED
        assert await model.told() == {"realtimeInput": {"activityEnd": {}}}
        # And nothing until the next.
        await conversation.engine.hear(piece(7))
        await ears.heard(b"".join(map(piece, range(1, 8))))
        assert await conversation.after(model, voice(PCM), ended()) == [Voice(PCM), Finished()]
        assert model.sound == b"".join(map(piece, range(3, 7)))
        # A transcript with no words before it is a speech whole.
        await ears.say(content(inputTranscription={"text": "cảm ơn"}))
        assert await conversation.nexts(3) == [STARTED, Heard("cảm ơn", final=True), ENDED]
        await model.heard(b"".join(map(piece, range(3, 8))))


async def test_words_that_come_to_nothing_end_their_speech(api: LiveApi) -> None:
    async with manual(api) as (conversation, _, ears):
        # Nothing begins without a word.
        await ears.say(interim(""), content(inputTranscription={"text": ""}))
        await ears.say(interim("à"), content(inputTranscription={"text": "à"}))
        await ears.say(interim("à"), content(inputTranscription={}))
        assert [await conversation.next() for _ in range(6)] == [
            STARTED,
            Heard("à", final=True),
            ENDED,
            STARTED,
            Heard("", final=True),
            ENDED,
        ]


async def test_the_transcriber_gives_way_to_another_between_two_speeches(api: LiveApi) -> None:
    async with manual(api, transcriber_life=0.5) as (conversation, _, ears):
        # Google closes the first, which says nothing of the next.
        await ears.say(leaves(0.1))
        ears = await api.session(TRANSCRIBER)
        await ears.say(interim("mấy giờ"))
        assert await conversation.next() == STARTED
        await asyncio.sleep(0.8)
        assert not ears.closed.is_set()
        await ears.say(content(inputTranscription={"text": "mấy giờ"}))
        await asyncio.wait_for(ears.closed.wait(), SOON)
        await api.session(TRANSCRIBER)


async def test_a_lost_transcriber_ends_the_speech_that_it_heard(api: LiveApi) -> None:
    async with manual(api) as (conversation, model, ears):
        await ears.say(interim("mấy giờ"))
        assert await conversation.next() == STARTED
        ears.break_off()
        assert await conversation.next() == Heard("", final=True)
        assert await conversation.next() == ENDED
        assert [await model.told() for _ in range(2)] == [
            {"realtimeInput": {"activityStart": {}}},
            {"realtimeInput": {"activityEnd": {}}},
        ]
        await api.session(TRANSCRIBER)


async def test_the_rest_of_a_speech_is_one_for_the_next_session_of_the_model(api: LiveApi) -> None:
    async with manual(api) as (conversation, model, ears):
        await ears.say(interim("mấy giờ"))
        assert await conversation.next() == STARTED
        await model.told()
        model.break_off()
        second = await api.session()
        assert await second.told() == {"realtimeInput": {"activityStart": {}}}
        await conversation.engine.hear(PCM)
        await second.heard(PCM)
        assert conversation.events.empty()
        await ears.say(content(inputTranscription={"text": "mấy giờ rồi"}))
        assert await second.told() == {"realtimeInput": {"activityEnd": {}}}
        # One that the model heard whole is asked of the session after, which hears the next.
        second.break_off()
        third = await api.session()
        assert await third.told() == asked(("user", "mấy giờ rồi"))
        await ears.say(content(inputTranscription={"text": "cảm ơn"}))
        assert [await third.told() for _ in range(2)] == [
            {"realtimeInput": {"activityStart": {}}},
            {"realtimeInput": {"activityEnd": {}}},
        ]


async def test_a_turn_is_dropped_though_the_model_has_no_session(api: LiveApi) -> None:
    async with manual(api) as (conversation, model, ears):
        api.refusals = [HANGS]
        model.break_off()
        async with asyncio.timeout(SOON):
            while api.connections < 3:
                await asyncio.sleep(0.01)
        await ears.say(content(inputTranscription={"text": "mấy giờ"}))
        assert [await conversation.next() for _ in range(3)] == [
            STARTED,
            Heard("mấy giờ", final=True),
            ENDED,
        ]
        await conversation.engine.drop()


async def test_speeches_that_no_session_heard_are_told_or_given_to_the_next(
    api: LiveApi,
) -> None:
    """Each once: one that a lost session heard whole, in words; and one that waits, in sound."""
    async with manual(api, connect_timeout=1) as (conversation, model, ears):
        await ears.say(content(inputTranscription={"text": "mấy giờ"}))
        assert await conversation.nexts(3) == [STARTED, Heard("mấy giờ", final=True), ENDED]
        assert await model.told() == {"realtimeInput": {"activityStart": {}}}
        assert await model.told() == {"realtimeInput": {"activityEnd": {}}}
        api.refusals = [HANGS]
        model.break_off()
        assert await conversation.nexts(2) == [ENDED, Waits()]
        await ears.say(content(inputTranscription={"text": "bật đèn"}))
        assert await conversation.nexts(3) == [STARTED, Heard("bật đèn", final=True), ENDED]
        second = await api.session()
        assert await second.told() == asked(("user", "mấy giờ"))
        assert await second.told() == {"realtimeInput": {"activityStart": {}}}
        assert await second.told() == {"realtimeInput": {"activityEnd": {}}}
        assert await conversation.after(second, voice(PCM), ended()) == [Voice(PCM), Finished()]


async def test_a_speech_with_no_words_that_waits_is_judged_all_the_same(api: LiveApi) -> None:
    async with manual(api, connect_timeout=1) as (conversation, model, ears):
        api.refusals = [Brief(1011, "")]
        model.break_off()
        await ears.say(interim("à"), content(inputTranscription={}))
        assert await conversation.nexts(3) == [STARTED, Heard("", final=True), ENDED]
        second = await api.session()
        assert await second.told() == {"realtimeInput": {"activityStart": {}}}
        assert await second.told() == {"realtimeInput": {"activityEnd": {}}}
        assert (await conversation.after(second, ended()))[-1] == Finished()


async def test_no_speech_that_waits_is_told_too_though_one_before_was_dropped(
    api: LiveApi,
) -> None:
    async with manual(api, connect_timeout=1) as (conversation, model, ears):
        api.refusals = [HANGS]
        model.break_off()
        async with asyncio.timeout(SOON):
            while api.connections < 3:
                await asyncio.sleep(0.01)
        for words in ("à", "bật đèn", "bật quạt"):
            await ears.say(content(inputTranscription={"text": words}))
            assert await conversation.nexts(3) == [STARTED, Heard(words, final=True), ENDED]
            if words == "à":
                await conversation.engine.drop()
        second = await api.session()
        assert "historyConfig" not in second.setup
        assert await second.told() == {"realtimeInput": {"activityStart": {}}}


@pytest.mark.parametrize("refusal", [429, (1011, QUOTAS[0])])
async def test_a_transcriber_past_its_quota_is_told(
    api: LiveApi, refusal: int | tuple[int, str]
) -> None:
    async with manual(api) as (conversation, _, ears):
        api.refusals = [refusal]
        ears.break_off()
        assert await conversation.next() == LimitReached()

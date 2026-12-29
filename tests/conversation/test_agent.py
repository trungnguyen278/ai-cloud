# SPDX-License-Identifier: MIT
"""The agent in a conversation (docs/decisions/0032-the-agent-process.md), with an engine that
says what the test says, and a room that the test holds: what the device is told, and when (the
cloud link, Turns and responses); what the engine is told; and how the conversation ends."""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from examples import steps
from rooms import Rooms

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
)
from ai_cloud.conversation.service import Agent
from ai_cloud.shared.protocols import protocol_schema

pytestmark = pytest.mark.anyio

FROM_AGENT = protocol_schema("cloud", "from_agent")
# Seconds that anything the test waits for may take.
SOON = 5.0
# The most of an answer's text in one message: response.text's delta.
DELTA = 4096
AGENT_LOG = "ai_cloud.conversation.service.agent"
SPEECH = (SpeechStarted(), SpeechEnded())


class Engine:
    """An engine that says what the test puts in it, and keeps what it is told."""

    hearing_rate = 16_000
    voice_rate = 24_000

    def __init__(self, answer_wait: float = 60) -> None:
        self.answer_wait = answer_wait
        self.says: asyncio.Queue[SpeechEvent | Exception | None] = asyncio.Queue()
        self.heard: asyncio.Queue[bytes] = asyncio.Queue()
        self.interrupted: list[float] = []
        self.dropped = 0
        self.closed = False
        # What it was saying as it is told to stop, or that a turn was dropped, which reaches
        # the agent before it does.
        self.stale: list[SpeechEvent] = []

    def say(self, *events: SpeechEvent) -> None:
        for event in events:
            self.says.put_nowait(event)

    async def events(self) -> AsyncGenerator[SpeechEvent]:
        while (event := await self.says.get()) is not None:
            if isinstance(event, Exception):
                raise event
            yield event

    async def hear(self, pcm: bytes) -> None:
        self.heard.put_nowait(pcm)

    async def interrupt(self, heard: float) -> None:
        await self._finish_saying()
        self.interrupted.append(heard)

    async def drop(self) -> None:
        await self._finish_saying()
        self.dropped += 1

    async def _finish_saying(self) -> None:
        self.say(*self.stale)
        self.stale = []
        while not self.says.empty():
            await asyncio.sleep(0)
        # What the agent took from it reached the agent's own inbox.
        await asyncio.sleep(0)

    async def aclose(self) -> None:
        self.closed = True


class Room:
    """The room, as the test holds it: a voice given to it plays at once, unless the test
    clears ``takes`` or ``plays``."""

    def __init__(self) -> None:
        self.joined: tuple[str, int, int] | None = None
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.voice: list[bytes] = []
        # Whether it takes more of the agent's voice, and whether what it took was played.
        self.takes, self.plays = asyncio.Event(), asyncio.Event()
        self.takes.set()
        self.plays.set()
        # Seconds of what it took that were not played, as the agent hushes.
        self.left = 0.0
        self.hushed = 0
        self.microphone: asyncio.Queue[bytes] = asyncio.Queue()
        self.texts: asyncio.Queue[str] = asyncio.Queue()
        self.out = asyncio.Event()

    async def join(self, device: str, *, hearing_rate: int, voice_rate: int) -> None:
        self.joined = (device, hearing_rate, voice_rate)

    async def heard(self) -> AsyncGenerator[bytes]:
        while True:
            yield await self.microphone.get()

    async def messages(self) -> AsyncGenerator[str]:
        while True:
            yield await self.texts.get()

    async def send(self, message: Mapping[str, Any]) -> None:
        self.sent.put_nowait(dict(message))

    async def play(self, pcm: bytes) -> None:
        self.voice.append(pcm)
        await self.takes.wait()

    async def played(self) -> None:
        await self.plays.wait()

    def hush(self) -> float:
        self.hushed += 1
        return self.left

    async def closed(self) -> None:
        await self.out.wait()

    # The test's side.

    async def hear(self) -> dict[str, Any]:
        """The next message of the agent's, which the protocol allows."""
        message = await asyncio.wait_for(self.sent.get(), SOON)
        assert FROM_AGENT.problem(message) is None, message
        return message

    async def hear_types(self, count: int) -> list[str]:
        return [(await self.hear())["type"] for _ in range(count)]

    def interrupted(self, response: str) -> None:
        self.texts.put_nowait(json.dumps({"type": "response.interrupted", "response": response}))


class Kept:
    """A store that keeps one conversation, or none."""

    def __init__(self, conversation: Conversation | None) -> None:
        self.kept = conversation
        self.reasons: list[str] = []
        # What its transactions fail with.
        self.failing: Exception | None = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Kept]:
        # A transaction takes a while.
        await asyncio.sleep(0)
        if self.failing is not None:
            raise self.failing
        yield self

    async def conversation(self, conversation_id: UUID) -> Conversation | None:
        return self.kept if self.kept and self.kept.id == conversation_id else None

    async def end(self, conversation_id: UUID, reason: str, now: datetime) -> bool:
        assert self.kept is not None and conversation_id == self.kept.id
        if self.reasons:
            return False
        self.reasons.append(reason)
        return True


def conversation(**changes: Any) -> Conversation:
    fields = {
        "id": uuid.uuid7(),
        "home_id": uuid.uuid7(),
        "device_id": uuid.uuid7(),
        "registered": datetime(2026, 12, 30, tzinfo=UTC),
        "trigger": "wake_word",
        "battery": 82.0,
        "charging": False,
        "time_zone": "Asia/Ho_Chi_Minh",
        "languages": ("vi", "en"),
        "create_time": datetime.now(UTC),
    }
    return Conversation(**(fields | changes))


@dataclass
class Held:
    """A conversation that the agent holds."""

    conversation: Conversation
    engine: Engine
    room: Room
    store: Kept
    task: asyncio.Task[None]

    async def over(self) -> str:
        """Why it ended, once the agent is out of it."""
        await asyncio.wait_for(self.task, SOON)
        assert self.engine.closed
        [reason] = self.store.reasons
        return reason


@asynccontextmanager
async def held(make_settings: Any, engine: Engine | None = None) -> AsyncIterator[Held]:
    """An agent in a conversation, which leaves it as the block ends."""
    engine, room = engine or Engine(), Room()
    kept = Kept(conversation())
    assert kept.kept is not None
    agent = Agent(
        make_settings().conversation,
        kept,  # type: ignore[arg-type]
        Rooms(),
        lambda _: engine,
    )
    task = asyncio.create_task(agent.attend(str(kept.kept.id), room))
    try:
        yield Held(kept.kept, engine, room, kept, task)
    finally:
        task.cancel()
        await asyncio.wait([task])


async def until(true: Any) -> None:
    async with asyncio.timeout(SOON):
        while not true():
            await asyncio.sleep(0.01)


# What the device is told.


async def test_a_turn_is_told_and_answered(make_settings: Any) -> None:
    """In its order: turn.start, turn.speech_end, response.start, its text beside its voice,
    and response.end once the voice was played."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        engine.say(SpeechStarted())
        started = await room.hear()
        assert started == {"type": "turn.start", "turn": started["turn"]}
        assert room.joined == (f"device-{talk.conversation.device_id}", 16_000, 24_000)
        room.plays.clear()
        engine.say(SpeechEnded(), Heard("mai mưa không", final=True, language="vi"))
        # 120 ms of voice.
        voice = bytes(range(240)) * 24
        engine.say(Said("Không, "), Voice(voice), Said("mai nắng."), Finished())
        assert await room.hear() == {"type": "turn.speech_end", "turn": started["turn"]}
        answer = await room.hear()
        response = answer["response"]
        assert answer == {
            "type": "response.start",
            "response": response,
            "turn": started["turn"],
            "language": "vi",
        }
        for delta in ("Không, ", "mai nắng."):
            text = {"type": "response.text", "response": response, "delta": delta}
            assert await room.hear() == text
        # The room had it in pieces of 50 ms, which it is still playing.
        assert b"".join(room.voice) == voice
        assert [len(piece) for piece in room.voice] == [2400, 2400, 960]
        assert room.sent.empty()
        room.plays.set()
        assert await room.hear() == {"type": "response.end", "response": response}
        assert engine.dropped == 0 and engine.interrupted == [] and room.hushed == 0


async def test_the_agent_s_part_of_the_conversation_example_runs_as_it_says(
    make_settings: Any,
) -> None:
    """The cloud link's example of a conversation, in its room: its control channel's part is
    a session's (tests/devices/test_sessions.py)."""
    # What the engine hears and says for each of the agent's messages, but response.start,
    # which comes with the first of its text.
    said = {
        "turn.start": lambda _: [SpeechStarted()],
        "turn.speech_end": lambda _: [
            SpeechEnded(),
            Heard("the weather", final=True, language="en"),
            ToolCalled(),
        ],
        "response.text": lambda message: [Voice(bytes(480)), Said(message["delta"])],
        "response.end": lambda _: [Finished()],
        "turn.cancel": lambda _: [SpeechEnded(), Heard("", final=True), Finished()],
    }
    names: dict[str, str] = {}

    def renamed(message: Mapping[str, Any], heard: Mapping[str, Any]) -> dict[str, Any]:
        """``message``, with the names that the agent gave its turns and its responses."""
        for field in ("turn", "response"):
            if field in message:
                names.setdefault(message[field], heard[field])
        return {
            field: names.get(value, value) if field in ("turn", "response") else value
            for field, value in message.items()
        }

    async with held(make_settings) as talk:
        due: list[Mapping[str, Any]] = []
        told = 0
        for step in steps("cloud", "conversation.json"):
            message = step.get("message")
            if message is not None and step["from"] == "device_in_room":
                talk.room.texts.put_nowait(
                    json.dumps({**message, "response": names[message["response"]]})
                )
                await until(lambda: talk.engine.interrupted)
            if message is None or step["from"] != "agent":
                continue
            due.append(message)
            if message["type"] not in said:
                continue
            talk.engine.say(*said[message["type"]](message))
            for each in due:
                heard = await talk.room.hear()
                assert heard == renamed(each, heard)
                told += 1
            due = []
        assert told == 12 and due == []
        # Each of the example's turns and responses has a name of its own.
        assert len(set(names.values())) == len(names) == 5
        assert talk.engine.dropped == 1
        # Its device ends it, and leaves: the end is the device's.
        talk.store.reasons.append("idle")
        talk.room.out.set()
        assert await talk.over() == "idle"


async def test_the_device_s_microphone_reaches_the_engine(make_settings: Any) -> None:
    async with held(make_settings) as talk:
        for pcm in (b"\x01\x00", b"\x02\x00"):
            talk.room.microphone.put_nowait(pcm)
            assert await asyncio.wait_for(talk.engine.heard.get(), SOON) == pcm


async def test_a_text_goes_no_further_ahead_than_the_voice(make_settings: Any) -> None:
    """The text that the room's voice holds up goes in one message, for the device takes so
    many a second (SEC-15), or in as many as its length asks for (response.text, delta)."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        room.takes.clear()
        words = ["đi " * 1000, "x" * 5000, "."]
        engine.say(*SPEECH, Voice(bytes(480)), *(Said(each) for each in words), Finished())
        assert await room.hear_types(3) == ["turn.start", "turn.speech_end", "response.start"]
        await until(lambda: engine.says.empty())
        await asyncio.sleep(0.05)
        assert room.sent.empty()
        room.takes.set()
        deltas = [(await room.hear())["delta"] for _ in range(2)]
        assert "".join(deltas) == "".join(words)
        assert [len(delta) for delta in deltas] == [DELTA, 3000 + 5001 - DELTA]
        assert (await room.hear())["type"] == "response.end"


# A turn that is dropped.


async def test_a_dropped_turn_is_told_and_nothing_is_said_of_it(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """turn.cancel, once the engine was told, whatever it says of it meanwhile; at the latest
    answer_wait after the speech."""
    caplog.set_level(logging.INFO, AGENT_LOG)
    async with held(make_settings, Engine(answer_wait=0.2)) as talk:
        engine, room = talk.engine, talk.room
        engine.stale = [ToolCalled(), Voice(bytes(480)), Said("What?"), Finished()]
        engine.say(*SPEECH)
        turn = (await room.hear())["turn"]
        assert await room.hear() == {"type": "turn.cancel", "turn": turn, "reason": "noise"}
        assert engine.dropped == 1
        # What it hears still counts, and the next turn is answered.
        engine.say(*SPEECH, Said("Yes."))
        assert await room.hear_types(4) == [
            "turn.start",
            "turn.speech_end",
            "response.start",
            "response.text",
        ]
        assert room.voice == []
    [record] = [r for r in caplog.records if r.getMessage() == "the agent dropped a turn"]
    assert (record.reason, record.conversation) == ("noise", str(talk.conversation.id))


async def test_a_turn_dropped_during_an_answer_leaves_the_answer(make_settings: Any) -> None:
    """A noise over an answer that the engine goes on with: it is said to its end."""
    async with held(make_settings, Engine(answer_wait=0.2)) as talk:
        engine, room = talk.engine, talk.room
        room.plays.clear()
        engine.say(*SPEECH, Said("One, "))
        await room.hear_types(4)
        engine.stale = [Said("two."), Finished()]
        engine.say(*SPEECH)
        assert await room.hear_types(3) == ["turn.start", "turn.cancel", "response.text"]
        room.plays.set()
        assert (await room.hear())["type"] == "response.end"


# An answer cut short.


async def test_the_device_interrupts_an_answer(make_settings: Any) -> None:
    """The person spoke over it: the device stopped it already (PERF-3), and the engine is
    told how much of it was heard. Nothing more of it is said, whatever the engine had said
    before it was told; what comes then answers the new turn."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        # Half a second before it, heard whole.
        engine.say(*SPEECH, Voice(bytes(24_000)), Finished())
        await room.hear_types(4)
        room.voice.clear()
        room.plays.clear()
        # A second of voice.
        engine.say(*SPEECH, Said("One, two, three"), Voice(bytes(48_000)))
        messages = [await room.hear() for _ in range(4)]
        await until(lambda: len(room.voice) == 20)
        room.left = 0.2
        # What it heard meanwhile counts.
        heard = [SpeechEnded(), Heard("wait", final=True, language="en")]
        engine.stale = [Said(", four"), *heard, Voice(bytes(480)), Finished()]
        engine.say(SpeechStarted())
        turn = (await room.hear())["turn"]
        room.interrupted(messages[2]["response"])
        await until(lambda: engine.interrupted)
        assert engine.interrupted == [pytest.approx(0.8)]
        assert room.hushed == 1
        room.plays.set()
        engine.say(Said("Yes?"))
        assert await room.hear() == {"type": "turn.speech_end", "turn": turn}
        answer = await room.hear()
        assert (answer["type"], answer["turn"]) == ("response.start", turn)
        assert (messages[2]["language"], answer["language"]) == ("vi", "en")
        assert (await room.hear())["delta"] == "Yes?"
        assert len(room.voice) == 20


async def test_an_interruption_of_another_answer_is_ignored(make_settings: Any) -> None:
    """It may have crossed the answer's end on its way, or name none."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        engine.say(*SPEECH, Said("One."), Finished())
        ended = (await room.hear(), await room.hear(), await room.hear())[2]["response"]
        assert await room.hear_types(2) == ["response.text", "response.end"]
        room.interrupted(ended)
        room.plays.clear()
        engine.say(*SPEECH, Said("Two."), Finished())
        await room.hear_types(4)
        room.interrupted(ended)
        room.interrupted(str(uuid.uuid7()))
        await until(room.texts.empty)
        room.plays.set()
        assert (await room.hear())["type"] == "response.end"
        assert engine.interrupted == [] and room.hushed == 0


async def test_an_answer_that_waits_behind_the_one_cut_is_answered_with_nothing(
    make_settings: Any,
) -> None:
    """Its turn was taken, and each turn has one answer (ai-platform's ADR-0026, d1.1). One
    that no turn asked for is not told at all."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        room.plays.clear()
        engine.say(*SPEECH, Said("One."), Finished())
        first = [await room.hear() for _ in range(4)]
        # The next one's answer comes whole before the first was played.
        engine.say(*SPEECH, Said("Two."), Voice(bytes(480)), Finished())
        engine.say(Said("Three."), Finished())
        second = [await room.hear() for _ in range(2)]
        await until(engine.says.empty)
        room.interrupted(first[2]["response"])
        await until(lambda: engine.interrupted)
        room.plays.set()
        started = await room.hear()
        assert (started["type"], started["turn"]) == ("response.start", second[0]["turn"])
        ended = {"type": "response.end", "response": started["response"]}
        assert await room.hear() == ended
        engine.say(SpeechStarted())
        assert (await room.hear())["type"] == "turn.start"
        assert room.voice == [] and room.sent.empty()


async def test_the_engine_stops_its_answer(make_settings: Any) -> None:
    """It heard the person before the device did: response.stop, which plays no more."""
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        room.plays.clear()
        engine.say(*SPEECH, Said("One, two"), Voice(bytes(480)))
        messages = [await room.hear() for _ in range(4)]
        engine.say(SpeechStarted(), Stopped())
        assert (await room.hear())["type"] == "turn.start"
        stop = {"type": "response.stop", "response": messages[2]["response"]}
        assert await room.hear() == stop
        assert room.hushed == 1
        # It stopped by itself.
        assert engine.interrupted == []
        # The device's own word of it, sent before it heard, changes nothing.
        room.interrupted(messages[2]["response"])
        engine.say(SpeechEnded(), Said("Yes?"))
        assert await room.hear_types(3) == ["turn.speech_end", "response.start", "response.text"]
        assert engine.interrupted == []


async def test_nothing_is_stopped_that_the_device_was_not_told_of(make_settings: Any) -> None:
    async with held(make_settings) as talk:
        talk.engine.say(Stopped(), SpeechStarted())
        assert (await talk.room.hear())["type"] == "turn.start"


# What the device says.


@pytest.mark.parametrize(
    "text",
    [
        "hunter2",
        "[]",
        '{"type": "response.interrupted"}',
        '{"type": "response.interrupted", "response": "hunter2"}',
        '{"type": "response.interrupted", "response": "hunter2", "response": 1}',
    ],
)
async def test_a_message_that_breaks_the_protocol_is_ignored(
    make_settings: Any, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    """And logged, without what it holds (SEC-5)."""
    async with held(make_settings) as talk:
        talk.room.texts.put_nowait(text)
        talk.engine.say(*SPEECH, Said("One."))
        assert len(await talk.room.hear_types(4)) == 4
        assert talk.engine.interrupted == []
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage() == "a device's message in its room breaks the protocol"
    assert "hunter2" not in record.problem


async def test_a_message_of_a_type_that_the_agent_does_not_know_is_ignored(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    async with held(make_settings) as talk:
        talk.room.texts.put_nowait('{"type": "response.liked", "how": "much"}')
        await until(talk.room.texts.empty)
        talk.engine.say(SpeechStarted())
        assert (await talk.room.hear())["type"] == "turn.start"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# How it ends.


@pytest.mark.parametrize(
    ("events", "told", "reason"),
    [
        # A goodbye, whose answer is not spoken: its turn is closed.
        ([*SPEECH, Goodbye(), Said("Bye!")], ["turn.start", "turn.speech_end"], "user"),
        (
            [*SPEECH, Heard("so I told her", final=True), Finished(), *SPEECH],
            ["turn.start", "turn.cancel"],
            "done",
        ),
        ([LimitReached()], [], "limit_reached"),
    ],
    ids=["goodbye", "not for the device", "limit"],
)
async def test_the_agent_ends_the_conversation(
    make_settings: Any, caplog: pytest.LogCaptureFixture, events, told, reason
) -> None:
    caplog.set_level(logging.INFO, AGENT_LOG)
    async with held(make_settings) as talk:
        talk.engine.say(*events)
        assert await talk.over() == reason
        assert await talk.room.hear_types(len(told)) == told
        assert talk.room.sent.empty()
    [record] = [r for r in caplog.records if r.getMessage() == "the agent ended a conversation"]
    assert (record.reason, record.conversation) == (reason, str(talk.conversation.id))


async def test_a_goodbye_cuts_what_is_playing(make_settings: Any) -> None:
    async with held(make_settings) as talk:
        engine, room = talk.engine, talk.room
        room.takes.clear()
        engine.say(*SPEECH, Said("One, two"), Voice(bytes(4800)))
        messages = [await room.hear() for _ in range(4)]
        engine.say(*SPEECH, Goodbye())
        assert await room.hear_types(2) == ["turn.start", "turn.speech_end"]
        stop = {"type": "response.stop", "response": messages[2]["response"]}
        assert await room.hear() == stop
        assert await talk.over() == "user"


@pytest.mark.parametrize("how", ["fails", "leaves"])
async def test_an_engine_that_stops_working_ends_it_error(
    make_settings: Any, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    async with held(make_settings) as talk:
        talk.engine.say(*SPEECH, Said("One, "))
        await talk.room.hear_types(4)
        talk.engine.says.put_nowait(OSError("no more") if how == "fails" else None)
        assert await talk.over() == "error"
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage() == "the agent failed in a conversation"
    assert record.conversation == str(talk.conversation.id)


async def test_a_room_that_the_agent_cannot_join_ends_it_error(
    make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(self: Room, device: str, **_rates: int) -> None:
        raise ConnectionError("no such room")

    monkeypatch.setattr(Room, "join", refused)
    async with held(make_settings) as talk:
        assert await talk.over() == "error"


async def test_the_agent_leaves_the_room_that_closes(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Its conversation ends error, unless it ended before: the first end is the one kept."""
    caplog.set_level(logging.INFO, AGENT_LOG)
    async with held(make_settings) as talk:
        talk.engine.say(SpeechStarted())
        await talk.room.hear()
        talk.room.out.set()
        assert await talk.over() == "error"
    async with held(make_settings) as talk:
        talk.engine.say(SpeechStarted())
        await talk.room.hear()
        talk.store.reasons.append("idle")
        talk.room.out.set()
        assert await talk.over() == "idle"
    ended = [r for r in caplog.records if r.getMessage() == "the agent ended a conversation"]
    assert len(ended) == 1
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_an_agent_told_to_stop_ends_its_conversation(make_settings: Any) -> None:
    """As a process whose drain is over does: the end is kept before the agent is gone, though
    it is told twice."""
    async with held(make_settings) as talk:
        talk.engine.say(SpeechStarted())
        await talk.room.hear()
        talk.task.cancel()
        # It is in its last transaction, or about to be.
        async with asyncio.timeout(SOON):
            while not talk.engine.closed:
                await asyncio.sleep(0)
        talk.task.cancel()
        await asyncio.wait([talk.task], timeout=SOON)
        assert talk.task.cancelled()
        await until(lambda: talk.store.reasons == ["error"])


async def test_an_end_that_the_store_cannot_keep_is_logged(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Its device, which the agent left, ends it, no_agent."""
    async with held(make_settings) as talk:
        talk.engine.say(SpeechStarted())
        await talk.room.hear()
        talk.store.failing = ConnectionError("the database is down")
        talk.engine.say(Goodbye())
        await asyncio.wait_for(talk.task, SOON)
        assert talk.store.reasons == []
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage() == "the agent could not end its conversation"


# A room whose conversation is no more.


def alone(make_settings: Any, kept: Conversation | None, rooms: Rooms) -> tuple[Agent, Kept]:
    """An agent that no engine helps: it holds no conversation."""

    def engines(_conversation: Conversation) -> Engine:
        pytest.fail("the agent asked for an engine")

    store = Kept(kept)
    settings = make_settings(conversation={"leave_timeout": 0.5, "leave_poll_interval": 0.05})
    return (
        Agent(settings.conversation, store, rooms, engines),  # type: ignore[arg-type]
        store,
    )


async def test_the_agent_closes_a_room_whose_conversation_the_cloud_does_not_hold(
    make_settings: Any,
) -> None:
    """LiveKit made it after its opening gave it up, and its home was forgotten since."""
    rooms, room = Rooms(), Room()
    agent, _ = alone(make_settings, None, rooms)
    name = str(uuid.uuid7())
    await agent.attend(name, room)
    assert rooms.closed == [name]
    assert room.joined is None


@pytest.mark.parametrize("leaves", [True, False])
async def test_the_agent_closes_the_room_of_a_conversation_that_ended(
    make_settings: Any, leaves: bool
) -> None:
    """Once its device left it, or after leave_timeout: a device whose room closes before it
    heard of the end takes its media for lost."""
    ended = conversation(end_time=datetime.now(UTC), end_reason="error")
    room, name, device = Room(), str(ended.id), f"device-{ended.device_id}"
    rooms = Rooms(opened=[name], present={(name, device), (name, "someone")})
    agent, store = alone(make_settings, ended, rooms)
    attending = asyncio.create_task(agent.attend(name, room))
    if leaves:
        await asyncio.sleep(0.15)
        assert rooms.closed == []
        rooms.present.discard((name, device))
        await asyncio.wait_for(attending, 0.3)
    else:
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(attending, SOON)
        assert asyncio.get_running_loop().time() - started >= 0.45
    assert rooms.closed == [name]
    assert room.joined is None and store.reasons == []


async def test_the_agent_leaves_a_room_that_is_no_conversation_s_alone(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """It is not the cloud's to close, and its name may be anything (SEC-5)."""
    rooms, room = Rooms(), Room()
    agent, _ = alone(make_settings, None, rooms)
    await agent.attend("hunter2", room)
    assert rooms.closed == [] and room.joined is None
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.getMessage() == "the agent was sent to a room that is no conversation's"
    assert "hunter2" not in str(vars(record))


async def test_a_store_that_fails_as_it_begins_fails_the_agent(make_settings: Any) -> None:
    """LiveKit Agents logs it; the device, which no agent joins, ends its conversation."""
    rooms, room = Rooms(), Room()
    agent, store = alone(make_settings, conversation(), rooms)
    store.failing = ConnectionError("the database is down")
    with pytest.raises(ConnectionError):
        await agent.attend(str(uuid.uuid7()), room)
    assert rooms.closed == [] and room.joined is None

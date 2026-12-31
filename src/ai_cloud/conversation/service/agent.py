# SPDX-License-Identifier: MIT
"""The agent in a conversation's room, from its joining to the conversation's end
(docs/decisions/0032-the-agent-process.md): it gives its engine what the device hears, tells the
device of the turns and the answers that ``Turns`` makes of the engine's events, and plays the
answers. It ends the conversation when ``Turns`` says so, and, ``error``, whenever it leaves it
otherwise: the store keeps the first end alone, whoever's it is, so a conversation that
its device ended already keeps its device's. What its engine's models take goes to the day's
budget, which ends the conversation as it runs out
(docs/decisions/0034-metering-and-the-daily-budget.md)."""

import asyncio
import logging
from collections import deque
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import LimitReached, SpeechEvent, forget_output
from ai_cloud.conversation.domain.turns import (
    AnswerEnded,
    AnswerSaid,
    AnswersStopped,
    AnswerStarted,
    AnswerVoiced,
    ConversationOver,
    Step,
    TurnDropped,
    Turns,
    TurnStarted,
    TurnTaken,
)
from ai_cloud.conversation.ports import Engine, Engines, Rooms, Stage, Store
from ai_cloud.conversation.service.closing import close_once_left
from ai_cloud.conversation.service.metering import Meter, budget_of
from ai_cloud.conversation.settings import ConversationSettings
from ai_cloud.devices.api import EndReason, device_identity
from ai_cloud.shared.protocols import Schema, Unreadable, protocol_schema, read_json

# The longest piece of an answer's text that one message carries ($defs/response_text, delta).
_DELTA_MAX = 4096
# Seconds of voice given to the room at once, as LiveKit Agents gives its own (RoomIO's audio
# output, 1.9.7): an answer cut short is cut so close to where the person spoke.
_FRAME = 0.05
# Bytes in a sample of an engine's audio.
_SAMPLE = 2

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Agent:
    @staticmethod
    def prepare() -> None:
        """Read what the device's messages in the room are checked against (the cloud link,
        Turns and responses: Validation), which takes a while the first time, before a
        conversation waits for it."""
        protocol_schema("cloud", "from_device_in_room")

    def __init__(
        self, settings: ConversationSettings, store: Store, rooms: Rooms, engines: Engines
    ) -> None:
        self._settings = settings
        self._store = store
        self._rooms = rooms
        self._engines = engines
        self._budget = budget_of(settings)
        self._from_device = protocol_schema("cloud", "from_device_in_room")

    async def attend(self, room: str, stage: Stage) -> None:
        """Hold the conversation that ``room`` is named for, on ``stage``, until it ends. A
        room whose conversation the cloud does not hold, or that ended, is closed instead,
        without joining it: LiveKit made it after an opening gave it up, and nothing else
        would close it before its ``empty_timeout``. The store's failure as it begins, the
        caller's: the device, which no agent joins, then ends the conversation itself,
        ``no_agent``."""
        try:
            conversation_id = UUID(room)
        except ValueError:
            log.warning("the agent was sent to a room that is no conversation's")
            return
        async with self._store.transaction() as store:
            conversation = await store.conversation(conversation_id)
        if conversation is None:
            log.info(
                "the agent closes the room of a conversation that the cloud does not hold",
                extra={"conversation": str(conversation_id)},
            )
            await self._rooms.close_room(str(conversation_id))
            return
        about = _about(conversation)
        if conversation.end_time is not None:
            log.info("the agent closes the room of a conversation that ended", extra=about)
            await close_once_left(
                self._settings, self._rooms, conversation.id, conversation.device_id
            )
            return
        reason: str = EndReason.ERROR
        engine: Engine | None = None
        meter = Meter(self._budget, self._store)
        try:
            engine = self._engines(conversation, meter.used)
            exchange = _Exchange(
                conversation, stage, engine, meter, self._from_device, self._settings
            )
            reason = await exchange.run()
        except Exception:
            log.exception("the agent failed in a conversation", extra=about)
        finally:
            try:
                # Kept though the process stops, and before the engine lets go of its model,
                # which takes a while, or never does.
                await asyncio.shield(self._end(conversation, reason))
            finally:
                try:
                    if engine is not None:
                        await self._close(engine, about)
                finally:
                    # What its models took last is told as they are let go of.
                    await asyncio.shield(meter.settle(self._settings.write_timeout))

    async def _close(self, engine: Engine, about: dict[str, str]) -> None:
        try:
            async with asyncio.timeout(self._settings.engine_timeout):
                await engine.aclose()
        except Exception:
            # What it holds goes with the conversation's process.
            log.exception("the agent could not close a conversation's engine", extra=about)

    async def _end(self, conversation: Conversation, reason: str) -> None:
        """End ``conversation`` for ``reason``, unless it ended: its event has the device's
        session send the end, and closes the room. A store that does not keep it within
        ``write_timeout`` failed."""
        about = _about(conversation)
        try:
            async with (
                asyncio.timeout(self._settings.write_timeout),
                self._store.transaction() as store,
            ):
                ended = await store.end(conversation.id, reason, now())
        except Exception:
            # The device, which the agent left, ends it, no_agent.
            log.exception("the agent could not end its conversation", extra=about)
            return
        if ended:
            log.info("the agent ended a conversation", extra={**about, "reason": str(reason)})


class _Exchange:
    """What the device and ``engine`` say to each other in ``conversation``, on ``stage``.
    What each says goes through one inbox, so that it is handled one at a time, in its
    order."""

    def __init__(
        self,
        conversation: Conversation,
        stage: Stage,
        engine: Engine,
        meter: Meter,
        from_device: Schema,
        settings: ConversationSettings,
    ) -> None:
        self._about = _about(conversation)
        self._device = device_identity(conversation.device_id)
        self._stage = stage
        self._engine = engine
        self._meter = meter
        self._from_device = from_device
        self._turns = Turns(
            conversation.languages, engine.answer_wait, settings.input_wait, settings.verdict_wait
        )
        self._engine_timeout = settings.engine_timeout
        # The engine's events, the device's messages, and None once the agent is out of the
        # room.
        self._inbox: asyncio.Queue[SpeechEvent | str | None] = asyncio.Queue()

    async def run(self) -> str:
        """Hold the exchange until it ends: why it did."""
        engine = self._engine
        async with asyncio.TaskGroup() as tasks:
            # The engine goes to work as the agent joins, each without the other.
            feeds = [tasks.create_task(self._listen())]
            await self._stage.join(
                self._device, hearing_rate=engine.hearing_rate, voice_rate=engine.voice_rate
            )
            log.info("the agent joined a conversation", extra=self._about)
            feeds += [
                tasks.create_task(feed) for feed in (self._hear(), self._read(), self._watch())
            ]
            speaker = _Speaker(self._stage, engine.voice_rate, tasks)
            feeds.append(tasks.create_task(self._spend(speaker)))
            reason = await self._follow(speaker)
            for feed in feeds:
                feed.cancel()
            speaker.leave()
        return reason

    async def _listen(self) -> None:
        async with aclosing(self._engine.events()) as events:
            async for event in events:
                self._inbox.put_nowait(event)
        raise RuntimeError("the engine left its conversation without a reason")

    async def _hear(self) -> None:
        async with aclosing(self._stage.heard()) as heard:
            async for pcm in heard:
                await self._engine.hear(pcm)

    async def _read(self) -> None:
        async with aclosing(self._stage.messages()) as messages:
            async for message in messages:
                self._inbox.put_nowait(message)

    async def _watch(self) -> None:
        await self._stage.closed()
        self._inbox.put_nowait(None)

    async def _spend(self, speaker: _Speaker) -> None:
        """Have the conversation end once the day has no room for its next turn. The answer
        that took the last of it is paid for, and is said whole."""
        await self._meter.spent()
        await speaker.quiet()
        self._inbox.put_nowait(LimitReached())

    async def _follow(self, speaker: _Speaker) -> str:
        clock = asyncio.get_running_loop().time
        while True:
            try:
                async with asyncio.timeout_at(self._turns.deadline):
                    event = await self._inbox.get()
            except TimeoutError:
                steps = self._turns.expired()
            else:
                if event is None:
                    # Its device ended it and left, or nothing holds it any more.
                    return EndReason.ERROR
                if isinstance(event, str):
                    await self._told(event, speaker)
                    continue
                steps = self._turns.after(event, clock())
            for step in steps:
                if isinstance(step, ConversationOver):
                    return step.reason
                await self._take(step, speaker)

    async def _take(self, step: Step, speaker: _Speaker) -> None:
        match step:
            case TurnStarted(turn):
                await self._stage.send({"type": "turn.start", "turn": str(turn)})
            case TurnTaken(turn):
                await self._stage.send({"type": "turn.speech_end", "turn": str(turn)})
            case TurnDropped(turn, reason):
                async with asyncio.timeout(self._engine_timeout):
                    await self._engine.drop()
                if not self._turns.answering:
                    forget_output(self._inbox, ends=False)
                log.info("the agent dropped a turn", extra={**self._about, "reason": str(reason)})
                await self._stage.send(
                    {"type": "turn.cancel", "turn": str(turn), "reason": str(reason)}
                )
            case AnswersStopped():
                if (cut := await speaker.hush()) is not None:
                    await self._stage.send({"type": "response.stop", "response": str(cut.response)})
            case _:
                speaker.say(step)

    async def _told(self, text: str, speaker: _Speaker) -> None:
        """The device's message ``text``: one that breaks the protocol is ignored, as is one
        about an answer that ended, which it may have crossed on its way, and one of a type
        that the agent does not know (the cloud link, Turns and responses)."""
        try:
            message = read_json(text)
            problem = self._from_device.problem(message)
        except Unreadable as error:
            message, problem = None, str(error)
        if problem is not None:
            log.warning(
                "a device's message in its room breaks the protocol",
                extra={**self._about, "problem": problem},
            )
            return
        match message:
            case {"type": "response.interrupted", "response": response}:
                if response != str(speaker.answering):
                    return
                # The device stopped it already, as the person spoke over it (PERF-3).
                if (cut := await speaker.hush()) is None:
                    return
                async with asyncio.timeout(self._engine_timeout):
                    await self._engine.interrupt(cut.heard)
                forget_output(self._inbox, ends=True)
                for step in self._turns.interrupted():
                    await self._take(step, speaker)


@dataclass(frozen=True)
class _Cut:
    """An answer cut short."""

    response: UUID
    # Seconds of its voice that were played.
    heard: float


class _Speaker:
    """What the agent says, in the order that its steps give it: each answer's start, its text
    beside its voice, and its end once the voice was played. Its text goes no further ahead
    than its voice, so an answer cut short shows no more than was said, but for the room's
    buffer."""

    def __init__(self, stage: Stage, voice_rate: int, tasks: asyncio.TaskGroup) -> None:
        self._stage = stage
        self._second = voice_rate * _SAMPLE
        self._frame = int(voice_rate * _FRAME) * _SAMPLE
        self._tasks = tasks
        self._steps: deque[Step] = deque()
        self._more = asyncio.Event()
        # Set while it has nothing to say, and no answer is under way.
        self._quiet = asyncio.Event()
        # The answer that the device was told of, until it is told of its end; and the seconds
        # of its voice that the room took.
        self.answering: UUID | None = None
        self._voiced = 0.0
        self._speaking = tasks.create_task(self._speak())

    def say(self, step: Step) -> None:
        """Say ``step`` after what is waiting. Pieces of text that wait together go in one
        message: the device takes so many a second at most (SEC-15)."""
        last = self._steps[-1] if self._steps else None
        if isinstance(step, AnswerSaid) and isinstance(last, AnswerSaid):
            self._steps[-1] = AnswerSaid(step.response, last.text + step.text)
        else:
            self._steps.append(step)
        self._quiet.clear()
        self._more.set()

    async def quiet(self) -> None:
        """Return once everything was said, to the end of the answer under way."""
        await self._quiet.wait()

    async def hush(self) -> _Cut | None:
        """Say nothing more of what is waiting or playing: the answer cut short, if the device
        was told of one."""
        self._speaking.cancel()
        await asyncio.wait([self._speaking])
        heard = max(0.0, self._voiced - self._stage.hush())
        cut = None if self.answering is None else _Cut(self.answering, heard)
        self.answering = None
        waiting = list(self._steps)
        self._steps.clear()
        for step in waiting:
            # The turn that it answers was taken, and waits for its answer: one with nothing
            # in it (ai-platform's ADR-0026, decision 1.1).
            if isinstance(step, AnswerStarted) and step.turn is not None:
                self.say(step)
                self.say(AnswerEnded(step.response))
        self._speaking = self._tasks.create_task(self._speak())
        return cut

    def leave(self) -> None:
        """Say nothing more."""
        self._speaking.cancel()

    async def _speak(self) -> None:
        while True:
            while not self._steps:
                self._more.clear()
                if self.answering is None:
                    self._quiet.set()
                await self._more.wait()
            match self._steps.popleft():
                case AnswerStarted(response, turn, language):
                    self.answering, self._voiced = response, 0.0
                    await self._stage.send(
                        {
                            "type": "response.start",
                            "response": str(response),
                            "turn": None if turn is None else str(turn),
                            "language": language,
                        }
                    )
                case AnswerSaid(response, text):
                    for at in range(0, len(text), _DELTA_MAX):
                        await self._stage.send(
                            {
                                "type": "response.text",
                                "response": str(response),
                                "delta": text[at : at + _DELTA_MAX],
                            }
                        )
                case AnswerVoiced(_, pcm):
                    for at in range(0, len(pcm), self._frame):
                        piece = pcm[at : at + self._frame]
                        # The room has it before it returns, once what it holds is full.
                        self._voiced += len(piece) / self._second
                        await self._stage.play(piece)
                case AnswerEnded(response):
                    await self._stage.played()
                    await self._stage.send({"type": "response.end", "response": str(response)})
                    self.answering = None


def _about(conversation: Conversation) -> dict[str, str]:
    """What a log says of ``conversation``."""
    return {"conversation": str(conversation.id), "device": str(conversation.device_id)}

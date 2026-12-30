# SPDX-License-Identifier: MIT
"""What the conversation module needs from outside: its store, what the devices know of their
devices and the sessions that carry them, and LiveKit's rooms; and, for the agent that holds a
conversation, the room that it joins and the engine that hears and answers
(docs/decisions/0032-the-agent-process.md)."""

from collections.abc import AsyncGenerator, Callable, Collection, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime
from typing import Any, Protocol
from uuid import UUID

from ai_cloud.conversation.domain.budget import Line, Spending, Use
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import SpeechEvent


class Transaction(Protocol):
    """One transaction of the store. Each change that ends a conversation, or forgets one that
    had not ended, writes its event in it (docs/decisions/0009-domain-events.md). Each that
    holds more than one conversation holds them in the order of their identifiers, or skips
    those that another transaction holds."""

    async def end_current(self, device_id: UUID, reason: str, now: datetime) -> int:
        """End the conversation that the device is in, if any, for ``reason``, at ``now``,
        holding it until the transaction ends; how many ended."""
        ...

    async def add(self, conversation: Conversation) -> bool:
        """Add ``conversation``, under way; False if the store holds its identifier, or if its
        device is in another, which a transaction added since ``end_current``."""
        ...

    async def current(self, device_id: UUID) -> Conversation | None:
        """The conversation that the device is in, if any."""
        ...

    async def conversation(self, conversation_id: UUID) -> Conversation | None:
        """``conversation_id``, under way or ended, if the store holds it."""
        ...

    async def ends(self, conversation_ids: Collection[UUID]) -> dict[UUID, str | None]:
        """Those of ``conversation_ids`` that the store holds: None for each that has not
        ended, and the reason that each other ended."""
        ...

    async def end(
        self, conversation_id: UUID, reason: str, now: datetime, *, device_id: UUID | None = None
    ) -> bool:
        """End ``conversation_id``, of ``device_id`` if given, for ``reason``, at ``now``, if
        it has not ended; whether it did."""
        ...

    async def hold_unended(self, conversation_ids: Collection[UUID]) -> set[UUID]:
        """Hold those of ``conversation_ids`` that have not ended, and that no other
        transaction holds, until this one ends: those held."""
        ...

    async def unended(self, *, after: UUID | None, limit: int) -> list[Conversation]:
        """Up to ``limit`` of the conversations that have not ended, by identifier, after
        ``after``."""
        ...

    async def forget_home(self, home_id: UUID) -> tuple[int, int]:
        """Forget every conversation of the home, with an end's event for each that had not
        ended: how many had not, and how many went."""
        ...

    async def forget_registration(
        self, device_id: UUID, registered: datetime, *, skip_locked: bool = False
    ) -> tuple[int, int]:
        """Forget every conversation of ``device_id`` under the registration ``registered``,
        with an end's event for each that had not ended, but, with ``skip_locked``, those
        that another transaction holds: how many had not ended, and how many went."""
        ...

    async def sweep_ended(self, *, before: datetime, limit: int) -> int:
        """Forget at most ``limit`` of the conversations that ended before ``before``; how
        many."""
        ...

    async def hold_budget(self) -> None:
        """Hold the budget until the transaction ends: no other that holds it adds to a day or
        opens a conversation meanwhile, in any process. Before the transaction holds any
        conversation, so that no two wait for each other
        (docs/decisions/0034-metering-and-the-daily-budget.md, decision 4)."""
        ...

    async def spending(self, day: date) -> Spending:
        """What ``day`` took so far, and how many conversations have not ended."""
        ...

    async def record(self, day: date, lines: Collection[Line]) -> None:
        """Add ``lines``, no two of the same model and kind but an estimate beside a count, to
        what ``day`` took."""
        ...

    async def lines(self, day: date) -> list[Line]:
        """What ``day`` took, by provider, model and kind."""
        ...


class Store(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Transaction]:
        """A transaction, committed if the block ends normally and rolled back otherwise."""
        ...


class Registry(Protocol):
    """The devices, as the worker reaches them."""

    async def registered(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        """Those of ``device_ids`` that their homes still hold, and the registration of
        each."""
        ...

    async def check(self, device_ids: Collection[UUID]) -> None:
        """Have the sessions of ``device_ids`` checked, wherever a replica holds them."""
        ...


class Registrations(Protocol):
    """The devices' registrations, as an opening checks them."""

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        """Whether the home of ``device_id`` still holds it under the registration
        ``registered``."""
        ...


class Rooms(Protocol):
    """LiveKit's rooms, one for each conversation, named by its identifier."""

    url: str

    def token(self, room: str, identity: str, *, data: bool) -> str:
        """A token that lets ``identity`` join ``room`` alone, and publish data with
        ``data``."""
        ...

    async def open_room(self, room: str, *, agent: str) -> None:
        """Make ``room``, which the agent registered as ``agent`` joins."""
        ...

    async def close_room(self, room: str) -> None:
        """Close ``room``, which disconnects everyone in it; one already closed is closed."""
        ...

    async def joined(self, room: str, identity: str) -> bool:
        """Whether ``identity`` is in ``room``, its media connected."""
        ...

    async def open_rooms(self, rooms: Collection[str]) -> set[str]:
        """Those of ``rooms`` that are open: LiveKit closes one that everyone left."""
        ...


class Stage(Protocol):
    """One conversation's room, as the agent in it has it: it hears the device alone, and
    speaks to it alone. Its audio is 16-bit samples, one channel."""

    async def join(self, device: str, *, hearing_rate: int, voice_rate: int) -> None:
        """Join the room, in which the device is ``device``: take its microphone at
        ``hearing_rate``, and publish the agent's voice at ``voice_rate``."""
        ...

    def heard(self) -> AsyncGenerator[bytes]:
        """What the device hears, piece by piece, from what it heard before the agent came
        (the cloud link, The room), for as long as the agent is in the room."""
        ...

    def messages(self) -> AsyncGenerator[str]:
        """The device's messages in the room, in their order."""
        ...

    async def send(self, message: Mapping[str, Any]) -> None:
        """Send ``message`` to the device. One that cannot be sent is logged, and dropped, as
        one that the network lost."""
        ...

    async def play(self, pcm: bytes) -> None:
        """Play ``pcm`` after what is playing, as the agent's voice: returns once the room
        takes more, well before it is played."""
        ...

    async def played(self) -> None:
        """Return once everything that ``play`` took has been played."""
        ...

    def hush(self) -> float:
        """Drop what ``play`` took and was not played: the seconds dropped."""
        ...

    async def closed(self) -> None:
        """Return once the agent is out of the room: closed, or its connection lost."""
        ...


class Engine(Protocol):
    """What hears a conversation, and answers: one for each, from its beginning to its end. It
    is the seam between the conversation and whichever model holds it (ADR-0003, decision 1).

    It goes to work as ``events`` is first read, before the agent is in the room, so that the
    model is ready as the device is; a failure ends ``events`` with its exception, and the
    conversation ``error``. Its audio is 16-bit samples, one channel.

    It alone knows of which speech each word and each answer is, as its model gives them in no
    order, and it gives none of an earlier one's: once the person speaks again, no word of what
    they said before comes, nor any answer to it, unless that answer is under way."""

    # The samples a second that it hears, and that it speaks.
    hearing_rate: int
    voice_rate: int
    # Seconds, from the end of a person's speech, past which it is taken to have nothing to
    # say of it: its own, from the measured delay of its model's first output (ai-platform's
    # ADR-0026, decision 1.2).
    answer_wait: float

    def events(self) -> AsyncGenerator[SpeechEvent]:
        """What it hears and says, as it comes, until the conversation ends."""
        ...

    async def hear(self, pcm: bytes) -> None:
        """Hear ``pcm``, silences included, which follows what it heard before."""
        ...

    async def interrupt(self, heard: float) -> None:
        """The person spoke over its answer, of which the device had played ``heard`` seconds:
        stop it, and forget the rest. No event of what it was saying comes once this returns.
        The device plays behind what the engine says, so it may be the answer before the one
        that it says now: neither is played any further."""
        ...

    async def drop(self) -> None:
        """The agent dropped the person's last speech: no event of an answer to it comes once
        this returns. An answer under way to one before goes on."""
        ...

    async def aclose(self) -> None:
        """Let go of what it holds, whether or not ``events`` was read, once it has told of what
        its models took."""
        ...


# What an engine tells of each use of a model, once the model's provider counted it, or once it is
# to be estimated since that provider never will; and until ``aclose`` returned.
type Used = Callable[[Use], None]


class Engines(Protocol):
    """The engine that the configuration names."""

    def __call__(self, conversation: Conversation, used: Used) -> Engine:
        """An engine for ``conversation``, which tells ``used`` what its models take."""
        ...

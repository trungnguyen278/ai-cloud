# SPDX-License-Identifier: MIT
"""What the conversation module needs from outside: its store, what the devices know of their
devices and the sessions that carry them, and LiveKit's rooms."""

from collections.abc import Collection
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol
from uuid import UUID

from ai_cloud.conversation.domain.model import Conversation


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

    async def forget_registration(self, device_id: UUID, registered: datetime) -> tuple[int, int]:
        """Forget every conversation of ``device_id`` under the registration ``registered``,
        with an end's event for each that had not ended: how many had not, and how many
        went."""
        ...

    async def sweep_ended(self, *, before: datetime, limit: int) -> int:
        """Forget at most ``limit`` of the conversations that ended before ``before``; how
        many."""
        ...


class Store(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Transaction]:
        """A transaction, committed if the block ends normally and rolled back otherwise."""
        ...


class Registry(Protocol):
    """The devices, as the worker reaches them."""

    async def registered(self, device_ids: Collection[UUID]) -> set[UUID]:
        """Those of ``device_ids`` that their homes still hold."""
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

    async def open_rooms(self, rooms: Collection[str]) -> set[str]:
        """Those of ``rooms`` that are open: LiveKit closes one that everyone left."""
        ...

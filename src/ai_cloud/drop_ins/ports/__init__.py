# SPDX-License-Identifier: MIT
"""What Drop In needs from outside: its store, what the accounts know of people, what the
devices know of their devices and the sessions that carry what the cloud asks of them, and
LiveKit's rooms."""

from collections.abc import Collection
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Protocol
from uuid import UUID

from ai_cloud.devices.api import ConversationStart, Replied, Target
from ai_cloud.drop_ins.domain.model import Asked, DropIn, Person, Principal, Retried


class Transaction(Protocol):
    """One transaction of the store. Each change that ends a Drop In, or forgets one that its
    device did not take, writes its event in it (docs/decisions/0009-domain-events.md). Each
    that holds more than one Drop In holds them in the order of their identifiers, or skips
    those that another transaction holds."""

    # The switch.

    async def switch(self, *, lock: bool) -> bool | None:
        """Whether the service allows Drop In, as an operator turned it last; None if none
        has. With ``lock``, the switch is held until the transaction ends, shared with others
        that hold it so: a turn waits for them, and their reads wait for a turn under way or
        waiting, in turn, and read what it turned."""
        ...

    async def turn(self, on: bool, now: datetime) -> None:
        """Turn the switch on or off, at ``now``, holding it alone until the transaction
        ends."""
        ...

    # Drop Ins.

    async def hold_idempotency_key(self, account_id: UUID, key: UUID) -> None:
        """Hold the account's Idempotency-Key until the transaction ends: another request
        with it waits."""
        ...

    async def retried(self, account_id: UUID, key: UUID, *, since: datetime) -> Retried | None:
        """The Drop In that the account asked for with ``key`` since ``since``, if any, but
        one that ended before its device joined: a problem leaves no Drop In to retry."""
        ...

    async def add(self, drop_in: DropIn, asked: Asked) -> bool:
        """Add ``drop_in``, pending, as ``asked``; False if its device holds another
        conversation that the cloud knows."""
        ...

    async def drop_in(self, drop_in_id: UUID) -> DropIn | None: ...

    async def current(self, device_id: UUID) -> DropIn | None:
        """The Drop In that the device is in, or that waits for it to join."""
        ...

    async def ends(self, drop_in_ids: Collection[UUID]) -> dict[UUID, str | None]:
        """Those of ``drop_in_ids`` that the store holds: None for each that has not ended,
        and the reason that each other ended."""
        ...

    async def start(self, drop_in_id: UUID, now: datetime) -> bool:
        """The device joined the pending ``drop_in_id`` at ``now``; False if it is no longer
        pending."""
        ...

    async def end(
        self,
        drop_in_id: UUID,
        reason: str,
        now: datetime,
        *,
        device_id: UUID | None = None,
        by_device: bool = False,
    ) -> bool:
        """End ``drop_in_id``, of ``device_id`` if given, for ``reason``, at ``now``, if it has
        not ended; whether it did. One that its device ended, ``by_device``, before the cloud
        saw it join, it took: it starts then, as a record."""
        ...

    async def end_all(self, reason: str, now: datetime) -> int:
        """End every Drop In that has not ended, for ``reason``, at ``now``; how many."""
        ...

    async def end_member(self, home_id: UUID, member_id: UUID, reason: str, now: datetime) -> int:
        """End every Drop In of the home that its person ``member_id`` asked for and that has
        not ended, for ``reason``, at ``now``; how many."""
        ...

    async def end_session(self, session_id: UUID, reason: str, now: datetime) -> int:
        """End every Drop In that the session ``session_id`` of an app asked for and that has
        not ended, for ``reason``, at ``now``; how many."""
        ...

    async def records(
        self, home_id: UUID, *, member_id: UUID | None, before: UUID | None, limit: int
    ) -> list[DropIn]:
        """Up to ``limit`` of the home's records, and Drop Ins under way, those of the person
        ``member_id`` alone if given, newest first, from the one before ``before``."""
        ...

    async def delete_record(self, drop_in_id: UUID, reason: str, now: datetime) -> bool:
        """Delete the record of ``drop_in_id``, ending it first, for ``reason``, at ``now``, if
        it is under way; whether it was there. Its row stays, as no record, for its device's
        session to read why it ended, until ``unstarted_retention``."""
        ...

    async def delete_ended(self, home_id: UUID) -> int:
        """Delete the records of the home's Drop Ins that have ended, as ``delete_record``
        deletes one: how many. Those under way keep theirs, and those that wait for their
        device stay as they are."""
        ...

    async def hold_unended(self, drop_in_ids: Collection[UUID]) -> set[UUID]:
        """Hold those of ``drop_in_ids`` that have not ended, and that no other transaction
        holds, until this one ends: those held."""
        ...

    async def forget_home(self, home_id: UUID) -> tuple[int, int]:
        """Forget every Drop In of the home, its records included, with an end's event for
        each that had not ended: how many had not, and how many went."""
        ...

    async def forget_unstarted(self, drop_in_id: UUID) -> bool:
        """Forget ``drop_in_id`` if it never started: its device refused it, or what allowed
        it went before the device was asked. Whether it had not ended either: otherwise the
        cloud ended it first."""
        ...

    async def end_abandoned(
        self, reason: str, now: datetime, *, before: datetime, limit: int
    ) -> int:
        """End, for ``reason``, at most ``limit`` of the pending Drop Ins asked before
        ``before``; how many."""
        ...

    async def sweep_unstarted(self, *, before: datetime, limit: int) -> int:
        """Forget at most ``limit`` of the Drop Ins that ended before ``before`` and never
        started; how many."""
        ...

    async def sweep_records(self, *, before: datetime, limit: int) -> int:
        """Forget at most ``limit`` of the records that ended before ``before``; how many."""
        ...

    async def unended(self, *, after: UUID | None, limit: int) -> list[DropIn]:
        """Up to ``limit`` of the Drop Ins that have not ended, by identifier, after
        ``after``."""
        ...


class Store(Protocol):
    def transaction(self) -> AbstractAsyncContextManager[Transaction]:
        """A transaction, committed if the block ends normally and rolled back otherwise."""
        ...


class People(Protocol):
    """What the accounts know of people."""

    async def principal(self, access_token: str) -> Principal:
        """The account and the session that ``access_token`` speaks for; ``Unauthenticated``
        otherwise."""
        ...

    async def person(self, account_id: UUID, home_id: UUID) -> Person | None:
        """The account's person in the home, if it has one."""
        ...


class Devices(Protocol):
    """What the devices know of their devices, and the sessions that carry what the cloud asks
    of them, on whichever replica holds each: the devices' api."""

    async def target(self, home_id: UUID, device_id: UUID) -> Target | None:
        """What the cloud knows of one of the home's devices for a Drop In on it; None if
        the home holds no such device."""
        ...

    async def count_relay(self, account_id: UUID, device_id: UUID) -> float:
        """0 if the rates of the requests relayed to the devices take one more from the account
        to the device, which counts against both; otherwise the seconds until both would, and
        nothing counts. ``RatesUnavailable``, shared's, if they cannot be counted now."""
        ...

    async def give_back_relay(self, account_id: UUID, device_id: UUID) -> None:
        """Give back what ``count_relay`` counted, for a request that the device was not asked
        after all; while the rates cannot count, it stays counted."""
        ...

    async def start(
        self, device_id: UUID, connection: UUID, start: ConversationStart, *, by: float
    ) -> Replied:
        """Send ``start`` in the session that ``connection`` holds; why it could not, unsent,
        or the device's refusal. ``DeviceTimedOut``, the devices', if none came by the loop's
        time ``by``: a device that joins the room answers nothing."""
        ...


class Registry(Protocol):
    """The devices, as the worker reaches them."""

    async def registered(self, device_ids: Collection[UUID]) -> Collection[UUID]:
        """Those of ``device_ids`` that their homes still hold."""
        ...

    async def check(self, device_ids: Collection[UUID]) -> None:
        """Have the sessions of ``device_ids`` checked, wherever a replica holds them."""
        ...


class Rooms(Protocol):
    """LiveKit's rooms, one for each Drop In, named by its identifier."""

    url: str

    def token(self, room: str, identity: str) -> str:
        """A token that lets ``identity`` join ``room`` alone."""
        ...

    async def open_room(self, room: str) -> None: ...

    async def close_room(self, room: str) -> None:
        """Close ``room``, which disconnects everyone in it; one already closed is closed."""
        ...

    async def joined(self, room: str, identity: str) -> bool:
        """Whether ``identity`` is in ``room``, its media connected."""
        ...

    async def open_rooms(self, rooms: Collection[str]) -> set[str]:
        """Those of ``rooms`` that are open: LiveKit closes one that everyone left."""
        ...

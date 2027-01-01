# SPDX-License-Identifier: MIT
"""What the devices need from outside: their store, the assertions they have seen, what the
accounts know of people, the lowest versions that the updates allow and the releases that
their channels offer, whether the service allows Drop In and the conversations that the cloud
holds, and, for the control channel, its connections, the presence of the devices whose channel
is open, the sessions that they may resume, the hints that reach the replica that holds one, and
the requests relayed to it."""

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from ai_cloud.devices.domain.capabilities import Capability
from ai_cloud.devices.domain.conversations import Opened, Refused, Requested
from ai_cloud.devices.domain.holds import Bond
from ai_cloud.devices.domain.link import Claim, Closed, Handing, Keeping, Record
from ai_cloud.devices.domain.model import (
    Allowed,
    Answer,
    Carried,
    Challenge,
    Description,
    Device,
    DeviceKey,
    FirstAnswer,
    Held,
    HeldKey,
    Kept,
    Reported,
)
from ai_cloud.devices.domain.requests import Answered, DeviceRequest, Relayed, Replied
from ai_cloud.shared.app_api import IdempotencyKey


class Transaction(Protocol):
    """Reads and writes that stand or fall together.

    A registration and a removal hold their home first, so that they happen one after the
    other, and the home's limit holds. Each transaction then deletes challenges, first
    answers, then devices with their keys, in that order, and the rows of each in the order
    of their keys, so that no two wait for each other in a circle.

    Forgetting a home, a person's place in it, or an account holds nothing: it forgets their
    challenges first. A registration that used one of them has it until it ends, and the
    rest waits for it; one that comes later finds its challenge gone. So nothing that a
    registration racing a deletion keeps outlives it.

    A rename holds its device, and nothing else: whoever deletes the device waits for it, or
    it finds the device gone. So do a confirmation and a device's request for a token, which
    keep what binds the device into its home. A registration of a device into its home again
    holds the device last, once its challenge is used, so a deletion waits for the
    registration at the challenge, before it reaches the device.
    """

    async def hold_home(self, home_id: UUID) -> None:
        """Hold the home's devices until the transaction ends, waiting for whoever holds
        them now."""
        ...

    # Challenges.

    async def add_challenge(self, challenge_hash: bytes, challenge: Challenge) -> None: ...

    async def use_challenge(
        self, challenge_hash: bytes, home_id: UUID, account_id: UUID, now: datetime
    ) -> bool:
        """Forget the challenge whose hash this is, if it was issued for that home to that
        account and is unexpired; whether it was. Of two transactions, one only uses it."""
        ...

    async def forget_challenge(self, challenge_hash: bytes) -> None:
        """Forget the challenge whose hash this is, whatever it was issued for."""
        ...

    async def sweep_expired_challenges(self, *, now: datetime, limit: int) -> int:
        """Delete at most ``limit`` challenges that expired by ``now``, of those that no other
        transaction holds; how many."""
        ...

    # Devices.

    async def device(self, device_id: UUID) -> Device | None:
        """The device with that identifier, in whatever home."""
        ...

    async def hold_device(self, device_id: UUID) -> Device | None:
        """The device with that identifier, in whatever home, held until the transaction
        ends: another that changes it waits for this one."""
        ...

    async def save_name(self, device: Device) -> None:
        """Keep the device's name and its version."""
        ...

    async def save_bond(self, device_id: UUID, bond: Bond) -> None:
        """Keep what binds the device into its home, and whether the cloud holds it (the cloud
        link 3.17, Held for its home). Its version stays."""
        ...

    async def key_holder(self, thumbprint: str) -> UUID | None:
        """The identifier of the device that holds the key with that thumbprint."""
        ...

    async def device_key(self, thumbprint: str) -> HeldKey | None:
        """The key with that thumbprint, and the device that holds it."""
        ...

    async def devices(self, home_id: UUID, *, after: UUID | None, limit: int) -> list[Device]:
        """The home's devices, in the order of their identifiers, from the one after
        ``after``."""
        ...

    async def count_devices(self, home_id: UUID) -> int: ...

    async def describe(
        self,
        device_id: UUID,
        registered: datetime,
        description: Description,
        link: tuple[int, int],
        reported: Reported,
    ) -> Kept | None:
        """Keep what the device's hello says: what it is, the version of the cloud link that
        it speaks, what it ``reported``, each part that it lacks as none, and those of its
        choices that it reports as its owner's, if it is still under the registration of
        ``registered``. Its owner's choices, as they are kept after it: for each, the value
        last reported as the owner's. None if the device is no longer under that
        registration."""
        ...

    async def report(self, device_id: UUID, registered: datetime, reported: Reported) -> bool:
        """Keep what the device's device.changed ``reported``, of which it holds at least one
        part, each other part as it was, and those of its choices that it reports as its
        owner's, if it is still under the registration of ``registered``; whether it is."""
        ...

    async def keep_session(
        self, device_id: UUID, registered: datetime, link: tuple[int, int], carried: Carried
    ) -> None:
        """Keep ``link`` as the version of the device's latest session, and forget each part
        of its reports that such a session does not carry, as a hello that lacks it does,
        with its owner's choices of an update that it cannot report, if it is still under the
        registration of ``registered``."""
        ...

    async def keep_capabilities(
        self, device_id: UUID, registered: datetime, definitions: Sequence[dict[str, Any]]
    ) -> None:
        """Keep ``definitions`` as what the device offers, in place of what was kept, if it is
        still under the registration of ``registered``."""
        ...

    async def capabilities(self, device_id: UUID) -> tuple[Capability, ...]:
        """What the device offers, as last kept: none of one whose catalogue the cloud never
        read."""
        ...

    async def registrations(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        """When each of these devices that the registry holds was registered."""
        ...

    async def add_device(self, device: Device, key: DeviceKey) -> bool:
        """Store the device with its key and its bond; whether it was stored: ``False`` if
        another transaction stored its identifier or its key first."""
        ...

    async def remove_device(self, home_id: UUID, device_id: UUID) -> bool:
        """Forget the device, if it is in that home, with the first answers that show it, its
        key and what it offers, and write its removal's event; whether it was there."""
        ...

    # What goes with a home, a person's place in it, or an account.

    async def forget_home(self, home_id: UUID) -> list[UUID]:
        """Forget what the devices keep for the home: its challenges, the first answers to
        requests about it, then its devices with their keys and what they offer, each with its
        removal's event; the devices it had."""
        ...

    async def forget_member(self, home_id: UUID, account_id: UUID) -> None:
        """Forget the challenges issued to the account for the home, then the first answers
        to its requests about the home."""
        ...

    async def forget_account(self, account_id: UUID) -> None:
        """Forget the challenges issued to the account, then the first answers to its
        requests."""
        ...

    # The first answers to requests with an Idempotency-Key.

    async def hold_idempotency_key(self, account_id: UUID, key: UUID) -> bool:
        """Hold the account's key until the transaction ends, without waiting; whether no
        other transaction holds it."""
        ...

    async def first_answer(
        self, account_id: UUID, key: UUID, *, since: datetime
    ) -> FirstAnswer | None:
        """What the key's first request was answered, if it came since ``since``."""
        ...

    async def add_first_answer(
        self,
        account_id: UUID,
        key: IdempotencyKey,
        home_id: UUID,
        device_id: UUID | None,
        answer: Answer,
        now: datetime,
    ) -> None:
        """Keep ``answer``, in place of an older answer under the same key. It goes with the
        home, and with ``device_id``, the device it shows, if it shows one."""
        ...

    async def sweep_first_answers(self, *, before: datetime, limit: int) -> int:
        """Delete at most ``limit`` first answers kept before ``before``, of those that no
        other transaction holds; how many."""
        ...


class Store(Protocol):
    """The devices' durable data."""

    def transaction(self) -> AbstractAsyncContextManager[Transaction]:
        """A transaction, committed when the block ends and rolled back if it raises."""
        ...


class Assertions(Protocol):
    """The assertions that devices have used, for as long as each is valid."""

    async def first_use(self, device_id: UUID, jti: str, until: datetime) -> bool:
        """Note that the device used the assertion with this ``jti``, until ``until``;
        whether it had not before. Of two requests with one assertion, one only gets
        ``True``."""
        ...


class Lowests(Protocol):
    """The lowest versions that the cloud allows, which the updates module keeps: the entry
    points give its api (docs/decisions/0014-updates.md)."""

    async def allowed(self, models: Collection[tuple[str, str]]) -> Allowed:
        """The lowests that apply to devices of ``models``, a kind and a model each."""
        ...


class DropInSwitch(Protocol):
    """The service's switch of Drop In, which the drop-ins module keeps: the entry points give
    its api (ai-platform's ADR-0027, decision 6)."""

    async def allowed(self) -> bool:
        """Whether the service allows Drop In now, as every replica reads it."""
        ...


class Conversations(Protocol):
    """The conversations that the cloud holds with devices, which the modules that open them
    keep, the conversation module's and Drop In's: the entry points give one port for both
    (the cloud link, Conversations; docs/decisions/0031-conversations.md). A device holds one
    at a time."""

    async def open(self, requested: Requested) -> Opened | Refused:
        """Open the conversation that a device's conversation.request asks for, in a room that
        an agent joins, and give the device's way into it; or why the cloud opens none. Its
        device holds no other, which it asks for outside any: one that the cloud still holds,
        ended without its end, the cloud ends ``error``."""
        ...

    async def current(self, device_id: UUID) -> Held | None:
        """The conversation that the cloud holds with ``device_id``, if any: one that it
        started, whether the device joined it yet or not."""
        ...

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        """Those of ``conversations`` that the cloud knows: None for each that it still holds,
        and the reason that it ended for each that ended. One that it does not know, it leaves
        out."""
        ...

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        """The device ``device_id`` ended ``conversation``, for ``reason``, as its
        conversation.end says: the cloud no longer holds it. One that ended before stays as it
        ended."""
        ...

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        """The cloud ends ``conversation`` of ``device_id``, for ``reason``, and sends its end
        in the session itself: the device's place in its home went, or its new session left
        the conversation out. One that ended before stays as it ended."""
        ...


class Releases(Protocol):
    """What the update channels offer devices, from the channels' files, which the updates
    module reads: the entry points give its api (the cloud link 3.9, Update notices;
    docs/decisions/0015-update-notices-and-requests.md). Each answer is from the files that it
    knows now, without I/O."""

    def announced(
        self, channel: str, kind: str, model: str, software: str, available: str | None
    ) -> str | None:
        """The version to announce to a device of ``kind`` and ``model`` that runs
        ``software``, follows ``channel`` and reports ``available``: the one that its channel
        offers it, if above ``available``, or if it reports none."""
        ...

    def notes(self, channel: str, kind: str, model: str, version: str) -> str | None:
        """The address of the notes of the release of ``version`` for ``kind`` and ``model``,
        from the file of ``channel``, if it gives one."""
        ...


class People(Protocol):
    """What the accounts know of the people who use the app."""

    async def account(self, access_token: str) -> UUID:
        """The account an app's access token speaks for; ``Unauthenticated`` if the token
        does not verify, or its session has ended."""
        ...

    async def in_home(self, account_id: UUID, home_id: UUID) -> bool:
        """Whether the account is a person of the home, who manages its devices: the owner or
        a member (the app API 1.18). ``False`` if the home does not exist."""
        ...


class Channel(Protocol):
    """A device's control channel, once open: a WebSocket today (docs/architecture.md,
    Modules). Sending on, or closing, a channel that is gone does nothing: what receives from
    it learns that it is gone."""

    async def receive(self) -> str | bytes | Closed:
        """The device's next message: text, or bytes for a binary one; once the channel is
        closed, how it closed."""
        ...

    async def send(self, text: str) -> None: ...

    async def close(self, code: int) -> None:
        """Close the channel with a WebSocket close code (RFC 6455, 7.4)."""
        ...


class Presence(Protocol):
    """Which connection is each device's newest open one, as every replica of the api sees
    it. A connection's presence lapses unless the replica that holds it keeps it."""

    async def arrive(self, device_id: UUID, connection: UUID) -> UUID | None:
        """Note ``connection`` as the device's newest; the connection it replaces, if any."""
        ...

    async def keep(self, held: Sequence[tuple[UUID, UUID]]) -> set[tuple[UUID, UUID]]:
        """Keep the presence of these connections, each ``(device, connection)``, noting it
        again where it lapsed; those that a newer connection of their device replaced."""
        ...

    async def leave(self, device_id: UUID, connection: UUID) -> None:
        """Forget ``connection``'s presence, if it is still the device's newest."""
        ...

    async def connected(self, device_ids: Collection[UUID]) -> set[UUID]:
        """Those of these devices that have a connection open."""
        ...

    async def connection(self, device_id: UUID) -> UUID | None:
        """The device's newest open connection, if it has one."""
        ...


class Sessions(Protocol):
    """The session of each device, as every replica sees it, for its device to resume it on
    any of them (the cloud link, Resuming a session): one at a time, written only by the
    connection that holds it, which keeps it while it lasts and gives it up as it ends. A
    session that a connection holds lapses unless the replica that holds it keeps it; one
    given up lasts ``resume_window``."""

    async def start(self, record: Record, connection: UUID) -> None:
        """Hold ``record``, a new session, for ``connection``, in place of any other of the
        device's."""
        ...

    async def claim(
        self,
        device_id: UUID,
        connection: UUID,
        session: UUID,
        registered: datetime,
        terms: str,
        minor: int,
    ) -> Record | Claim:
        """Take the device's session ``session`` for ``connection``, if it is the device's
        under the registration ``registered``, with the terms ``terms`` and a version not
        above ``minor``: what was kept of it, once given up. One that a connection still
        holds is asked of it, and waits (``WAITING``) until it is handed over; why not
        otherwise. A newer claim takes the place of an older one."""
        ...

    async def take(
        self,
        device_id: UUID,
        connection: UUID,
        session: UUID,
        registered: datetime,
        terms: str,
        *,
        last: bool,
    ) -> Record | Claim:
        """What was kept of the session that ``connection`` claimed, with the registration and
        the terms that its claim compared, once handed over to it; ``WAITING`` until then,
        ``SUPERSEDED`` once a newer connection claimed it or took it, and ``GONE`` once the
        cloud no longer holds it. The ``last`` try
        withdraws the claim, if the session was not handed over: the connection that holds it
        then gives it up for ``resume_window`` as it ends."""
        ...

    async def keep(self, held: Sequence[tuple[UUID, UUID, UUID]]) -> dict[UUID, Keeping]:
        """Keep the sessions that these connections hold, each ``(device, connection,
        session)``; what became of each, by connection."""
        ...

    async def hand(self, record: Record, connection: UUID) -> Handing:
        """Give up the session that ``connection`` holds, as ``record`` has it now: to the
        connection that claimed it, if one did, or for ``resume_window``."""
        ...

    async def end(self, device_id: UUID, connection: UUID, session: UUID) -> None:
        """Forget the session, if ``connection`` still holds it: nothing resumes it."""
        ...

    async def forget(self, device_ids: Collection[UUID]) -> None:
        """Forget the sessions of ``device_ids``, whoever holds them: a device removed from
        its home resumes none, and the cloud keeps nothing that was sent to it."""
        ...


class Hints(Protocol):
    """Hints to the replicas of the api that a device's standing may have changed: removed,
    revoked, or connected anew. Each may be lost, and arrives at every replica, which checks
    the device's connections it holds against the registry and the presence."""

    async def publish(self, device_ids: Collection[UUID]) -> None: ...

    def listen(self) -> AsyncIterator[UUID]:
        """The devices named in hints published from now on, until the listening fails."""
        ...


class Relay(Protocol):
    """Update requests on their way to the replica that holds the device's session, and their
    answers on their way back to the replica that asked (docs/decisions/0015-update-notices-
    and-requests.md). Each reaches the replicas listening at the time, once at most: the
    replica that asked stops waiting after ``device_answer_timeout``."""

    # Where this replica hears the answers to its requests.
    address: UUID

    async def ask(self, relayed: Relayed) -> None:
        """Send ``relayed`` to every replica."""
        ...

    async def answer(self, relayed: Relayed, replied: Replied) -> None:
        """Send ``replied`` to ``relayed`` to the replica that asked."""
        ...

    def listen(self) -> AsyncIterator[Relayed | Answered]:
        """The requests to every replica, and the answers to this one's, from now on, until
        the listening fails."""
        ...


class Requests(Protocol):
    """The requests that the devices' sessions carry, on whichever replica of the api holds
    each: the control channels' own."""

    async def ask(
        self, device_id: UUID, connection: UUID, request: DeviceRequest, *, by: float | None = None
    ) -> Replied:
        """Relay ``request`` to the session of ``device_id`` that ``connection`` holds; the
        device's reply, or why the session could not take it, unsent. ``DeviceTimedOut`` if
        none came by the event loop's time ``by``, or within ``device_answer_timeout`` if not
        given."""
        ...

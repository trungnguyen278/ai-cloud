# SPDX-License-Identifier: MIT
"""Dropping in: a person of a home opens a Drop In on one of its devices, the cloud waits for
the device to join its room, and it lasts until one side ends it (the app API 1.17, Dropping
in; the cloud link 3.15, Drop In; ai-platform's ADR-0027; docs/decisions/0021-livekit-rooms.md).

The cloud answers the request once the device has joined, which LiveKit tells it, since a
device that takes a Drop In answers nothing on the cloud link. Whatever ends a Drop In, the
first end written stands, and its event closes the room and has the device's session send the
cloud's end (docs/decisions/0009-domain-events.md). Each answer, and each problem in its order,
is the app API's.
"""

import asyncio
import enum
import logging
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

from ai_cloud.devices.api import (
    ConversationStart,
    DeviceTimedOut,
    EndReason,
    Replied,
    Reply,
    Target,
)
from ai_cloud.drop_ins.domain.errors import (
    DeviceBusy,
    DeviceFailed,
    DeviceNotConnected,
    DropInNotAllowed,
    DropInUnavailable,
    IdempotencyKeyBusy,
    IdempotencyKeyReused,
    NotFound,
    RateLimited,
    RoleRequired,
    Unauthenticated,
)
from ai_cloud.drop_ins.domain.errors import DeviceTimedOut as NoAnswer
from ai_cloud.drop_ins.domain.model import (
    Asked,
    DropIn,
    Media,
    Person,
    Principal,
    Started,
    State,
    device_identity,
    person_identity,
)
from ai_cloud.drop_ins.domain.switch import allowed
from ai_cloud.drop_ins.ports import Devices, People, Rooms, Store, Transaction
from ai_cloud.drop_ins.settings import DropInsSettings
from ai_cloud.shared.app_api import AppApiSettings, IdempotencyKey, Page, page_of
from ai_cloud.shared.rates import RatesUnavailable
from ai_cloud.shared.redis import UNREACHABLE

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class _Joined(enum.Enum):
    # The device joined the room, as LiveKit says.
    JOINED = enum.auto()


# What the wait for the device ends with: it joined; the device refused, or its session could
# not take the request; the Drop In ended, or went, before the cloud saw it join; or nothing
# came in time, None.
type _Waited = _Joined | Reply | DropIn | None
# The same, with whether the device was asked, as the request's answer says.
type _Heard = _Joined | Replied | DropIn | None


class DropInsService:
    def __init__(
        self,
        *,
        settings: DropInsSettings,
        app_api: AppApiSettings,
        answer_timeout: float,
        store: Store,
        people: People,
        devices: Devices,
        rooms: Rooms | None,
    ) -> None:
        """``answer_timeout`` is the devices' ``device_answer_timeout``: how long a request
        waits for the device to join or refuse. ``rooms`` is None when the deployment names no
        LiveKit server: the service then allows no Drop In."""
        self._settings = settings
        self._retention = timedelta(seconds=app_api.idempotency_retention)
        self._answer_timeout = answer_timeout
        self._store = store
        self._people = people
        self._devices = devices
        self._rooms = rooms

    async def authenticate(self, access_token: str) -> Principal:
        return await self._people.principal(access_token)

    async def start(
        self,
        access_token: str,
        principal: Principal,
        home_id: UUID,
        device_id: UUID,
        key: IdempotencyKey,
    ) -> Started:
        """Open a Drop In on one of the home's devices, for anyone in it, and answer once the
        device has joined its room, within ``device_answer_timeout``; a retry with the same
        key gets the same Drop In. Each problem leaves no Drop In, and the cloud answers the
        first that holds, in the app API's order. ``access_token``, which ``principal`` came
        from, is read again should the Drop In end before the device joins."""
        person = await self._person(principal, home_id)
        asked = Asked(principal.account_id, principal.session_id, key.key, key.fingerprint)
        moment = now()
        async with self._store.transaction() as store:
            # Held until the Drop In is added: a retry meanwhile waits, then finds it.
            await store.hold_idempotency_key(principal.account_id, key.key)
            retried = await store.retried(
                principal.account_id, key.key, since=moment - self._retention
            )
            if retried is not None:
                if retried.fingerprint != key.fingerprint:
                    raise IdempotencyKeyReused("the Idempotency-Key came with another request")
                if retried.drop_in.state is State.PENDING:
                    raise IdempotencyKeyBusy("the first request with this key still runs")
                return self._started(retried.drop_in)
            # The switch is held from its read until the Drop In is stored: a turn that ends
            # every Drop In waits for it, then ends this one too, and one under way has the
            # read wait, then read what it turned (the app API, Dropping in: "Turning it off
            # ends each Drop In under way"; docs/decisions/0020-drop-in.md, decision 3).
            target = await self._target(store, home_id, device_id, lock=True)
            if not (target.on and target.allowed):
                raise DropInNotAllowed("the device does not allow a Drop In")
            drop_in = DropIn(
                id=uuid.uuid7(),
                home_id=home_id,
                device_id=device_id,
                device_name=target.name,
                member_id=person.member_id,
                display_name=person.display_name,
                create_time=moment,
                start_time=None,
                end_time=None,
                end_reason=None,
            )
            if not await store.add(drop_in, asked):
                raise DeviceBusy("the device is in another conversation")
            if target.connection is None:
                raise DeviceNotConnected("the device's control channel is not open")
        try:
            await self._still_theirs(access_token, drop_in)
            await self._counted(principal.account_id, drop_in)
            return await self._open(drop_in, principal.account_id, target.connection, access_token)
        except BaseException:
            # A request that fails, or is cancelled, leaves no Drop In waiting for it.
            await asyncio.shield(self._end_pending(drop_in.id))
            raise

    async def end(self, principal: Principal, home_id: UUID, drop_in_id: UUID) -> DropIn:
        """End a Drop In, for the person who dropped in and the owner: the Drop In
        as it ended. One that has ended answers as it is. While the service allows none, the
        cloud answers drop_in_unavailable, after the roles' problems, as it does a start (the
        app API 1.17, Dropping in: "every request below but the records'")."""
        person = await self._person(principal, home_id)
        async with self._store.transaction() as store:
            _seen(await store.drop_in(drop_in_id), home_id, person)
            await self._check_allowed(store, lock=False)
            if await store.end(drop_in_id, EndReason.USER, now()):
                log.info("a Drop In was ended", extra={"drop_in": str(drop_in_id)})
            # Read again, whichever end stood: another may have come first.
            return _seen(await store.drop_in(drop_in_id), home_id, person)

    # The records, which the requests read and delete while the service allows no Drop In
    # too (the app API 1.17, Dropping in: "every request below but the records'").

    async def records(
        self, principal: Principal, home_id: UUID, page_size: int, before: UUID | None
    ) -> Page[DropIn]:
        """A page of the home's records, and Drop Ins under way, newest first, from the one
        after ``before``: all of them for the owner, and their own for a
        member."""
        person = await self._person(principal, home_id)
        async with self._store.transaction() as store:
            found = await store.records(
                home_id,
                member_id=None if person.owns else person.member_id,
                before=before,
                limit=page_size + 1,
            )
        return page_of(found, page_size, lambda drop_in: drop_in.id)

    async def record(self, principal: Principal, home_id: UUID, drop_in_id: UUID) -> DropIn:
        """One of the home's records, or a Drop In under way, for those who read it."""
        person = await self._person(principal, home_id)
        async with self._store.transaction() as store:
            return _seen(await store.drop_in(drop_in_id), home_id, person)

    async def delete(self, principal: Principal, home_id: UUID, drop_in_id: UUID) -> None:
        """Delete one of the home's records, for its owner alone, ending it first, user, if it
        is under way, as :end does (PRIV-4). Another's record that a member may not read is
        not found before their role is refused (SEC-6)."""
        person = await self._person(principal, home_id)
        async with self._store.transaction() as store:
            _seen(await store.drop_in(drop_in_id), home_id, person)
            if not person.owns:
                raise RoleRequired("only the home's owner deletes a Drop In's record")
            if not await store.delete_record(drop_in_id, EndReason.USER, now()):
                raise NotFound("no such Drop In among the person's")
        log.info("a Drop In's record was deleted", extra={"drop_in": str(drop_in_id)})

    async def delete_ended(self, principal: Principal, home_id: UUID) -> None:
        """Delete the records of all the home's Drop Ins that have ended, for its owner alone,
        also when there is none, and return once they are deleted (the app API 1.20, Dropping
        in; ai-platform's ADR-0030). A Drop In under way goes on, and keeps its record; one
        that waits for its device has none. A member is refused, with records of their own
        too, whatever the service's switch."""
        person = await self._person(principal, home_id)
        if not person.owns:
            raise RoleRequired("only the home's owner deletes a home's Drop In records")
        async with self._store.transaction() as store:
            deleted = await store.delete_ended(home_id)
        log.info(
            "a home's Drop In records were deleted",
            extra={"home": str(home_id), "drop_ins": deleted},
        )

    # Helpers.

    async def _person(self, principal: Principal, home_id: UUID) -> Person:
        person = await self._people.person(principal.account_id, home_id)
        if person is None:
            raise NotFound("no such home among the account's")
        return person

    async def _target(
        self, store: Transaction, home_id: UUID, device_id: UUID, *, lock: bool
    ) -> Target:
        """The device, if the cloud would ask it for a Drop In: the problems that come before
        the device's own answer, but for those of the conversations and its connection. With
        ``lock``, the switch is held until the transaction ends."""
        target = await self._devices.target(home_id, device_id)
        if target is None:
            raise NotFound("no such device in the home")
        await self._check_allowed(store, lock=lock)
        if not target.takes:
            raise DropInUnavailable("the device takes no Drop In")
        return target

    async def _check_allowed(self, store: Transaction, *, lock: bool) -> None:
        if not allowed(await store.switch(lock=lock), served=self._rooms is not None):
            raise DropInUnavailable("the service does not allow Drop In")

    async def _still_theirs(self, access_token: str, drop_in: DropIn) -> None:
        """Check the session of the person's app and the person again, now that ``drop_in``
        is stored: an end of that session, a deletion of the home, or of their place in it,
        that came since the first check either finds the Drop In, or came before this one,
        which forgets it. None outlives what it was asked for (PRIV-4)."""
        try:
            principal = await self._people.principal(access_token)
            await self._person(principal, drop_in.home_id)
        except Unauthenticated, NotFound:
            async with self._store.transaction() as store:
                await store.forget_unstarted(drop_in.id)
            raise

    async def _counted(self, account_id: UUID, drop_in: DropIn) -> None:
        """Count the request against the rates of the requests relayed to the devices, once
        nothing else refuses it and before the device is asked. Past either, or while they
        cannot count, the cloud forgets ``drop_in``: the request leaves no Drop In, and its
        Idempotency-Key keeps no answer, so that the same request after Retry-After is a new
        one (the app API 1.22, How often a device is asked; ADR-0027)."""
        try:
            wait = await self._devices.count_relay(account_id, drop_in.device_id)
            if wait > 0:
                raise RateLimited(wait)
        except RateLimited, RatesUnavailable:
            async with self._store.transaction() as store:
                await store.forget_unstarted(drop_in.id)
            raise

    async def _open(
        self, drop_in: DropIn, account_id: UUID, connection: UUID, access_token: str
    ) -> Started:
        """Open ``drop_in``'s room, ask its device to join it, and answer as the wait ends,
        within ``device_answer_timeout`` from now: every call of LiveKit's counts, the room's
        opening too, which LiveKit's client tries again in other regions of LiveKit Cloud.
        While Redis cannot carry the request to the device, the cloud answers as while the
        rates cannot count: the request counts nothing and leaves no Drop In, and its
        Idempotency-Key keeps no answer (docs/decisions/0027-rates-without-redis.md)."""
        rooms = self._served()
        deadline = asyncio.get_running_loop().time() + self._answer_timeout
        try:
            waited = await self._ask(rooms, drop_in, account_id, connection, deadline)
        except UNREACHABLE:
            await self._devices.give_back_relay(account_id, drop_in.device_id)
            async with self._store.transaction() as store:
                await store.forget_unstarted(drop_in.id)
            raise
        match waited:
            case _Joined.JOINED:
                async with self._store.transaction() as store:
                    started = await store.start(drop_in.id, now())
                    found = await store.drop_in(drop_in.id)
                if started and found is not None:
                    log.info("a Drop In started", extra={"drop_in": str(drop_in.id)})
                    return self._started(found)
                return await self._gone(drop_in, found, access_token)
            case Reply() as reply:
                async with self._store.transaction() as store:
                    refused = await store.forget_unstarted(drop_in.id)
                    found = await store.drop_in(drop_in.id)
                if not refused:
                    return await self._gone(drop_in, found, access_token)
                log.info(
                    "a device did not take a Drop In",
                    extra={"drop_in": str(drop_in.id), "reply": str(reply)},
                )
                raise _refusal(reply)
            case None:
                async with self._store.transaction() as store:
                    timed_out = await store.end(drop_in.id, EndReason.ERROR, now())
                    found = await store.drop_in(drop_in.id)
                if timed_out:
                    log.info("a Drop In did not start in time", extra={"drop_in": str(drop_in.id)})
                    raise NoAnswer("the Drop In did not start in time")
                return await self._gone(drop_in, found, access_token)
            case ended:
                return await self._gone(drop_in, ended, access_token)

    async def _ask(
        self, rooms: Rooms, drop_in: DropIn, account_id: UUID, connection: UUID, deadline: float
    ) -> _Waited:
        """Open the room, ask the device to join it, and wait, until ``deadline``: what the
        cloud saw first, or None when neither LiveKit nor the device answered in time, which
        the cloud answers as a gateway that timed out (RFC 9110, 15.6.5). What the device was
        not asked, since the room did not open or its session could not take the request,
        does not count for ``account_id`` (the app API 1.22, How often a device is asked)."""
        room = str(drop_in.id)
        opened = False
        try:
            async with asyncio.timeout_at(deadline):
                await rooms.open_room(room)
            opened = True
        except TimeoutError:
            log.warning("LiveKit did not open a Drop In's room in time", extra={"drop_in": room})
            return None
        finally:
            if not opened:
                await asyncio.shield(self._devices.give_back_relay(account_id, drop_in.device_id))
        start = ConversationStart(
            conversation=drop_in.id,
            url=rooms.url,
            token=rooms.token(room, device_identity(drop_in.device_id)),
            identity=person_identity(drop_in.member_id),
            name=drop_in.display_name,
        )
        asking = asyncio.create_task(
            self._devices.start(drop_in.device_id, connection, start, by=deadline)
        )
        try:
            heard = await self._wait(drop_in, asking, deadline)
        finally:
            asking.cancel()
        if not isinstance(heard, Replied):
            return heard
        if not heard.sent:
            await self._devices.give_back_relay(account_id, drop_in.device_id)
        return heard.reply

    async def _wait(
        self, drop_in: DropIn, asking: asyncio.Task[Replied], deadline: float
    ) -> _Heard:
        """Wait for the device to join the room, until ``deadline``: what the cloud saw
        first."""
        rooms = self._served()
        room, identity = str(drop_in.id), device_identity(drop_in.device_id)
        try:
            async with asyncio.timeout_at(deadline):
                while True:
                    if asking.done():
                        try:
                            return asking.result()
                        except DeviceTimedOut:
                            return None
                    if await rooms.joined(room, identity):
                        return _Joined.JOINED
                    async with self._store.transaction() as store:
                        found = await store.drop_in(drop_in.id)
                    if found is None or found.end_time is not None:
                        return found if found is not None else drop_in
                    await asyncio.wait({asking}, timeout=self._settings.join_poll_interval)
        except TimeoutError:
            return None

    async def _gone(self, asked: DropIn, found: DropIn | None, access_token: str) -> Started:
        """The answer for a Drop In that ended, or went, before the cloud saw its device join:
        one that the device took, and ended itself, ended; otherwise the problem that what
        ended it makes, as the cloud would answer the request now: 401 once the session of
        the person's app has ended, 404 once they or the device have left the home, and 409
        drop_in_unavailable once the service's switch is off (the app API 1.17, Dropping
        in: "While the cloud waits")."""
        if found is not None and found.start_time is not None:
            return self._started(found)
        await self._person(await self._people.principal(access_token), asked.home_id)
        async with self._store.transaction() as store:
            await self._target(store, asked.home_id, asked.device_id, lock=False)
        raise DeviceFailed("the Drop In ended before the device joined")

    def _started(self, drop_in: DropIn) -> Started:
        """``drop_in``, as a request that starts it answers: with the person's media while it
        lasts, made again for a retry, since the cloud keeps no token."""
        if drop_in.end_time is not None:
            return Started(drop_in, None)
        rooms = self._served()
        token = rooms.token(str(drop_in.id), person_identity(drop_in.member_id))
        return Started(drop_in, Media(rooms.url, token))

    def _served(self) -> Rooms:
        """The rooms of a Drop In under way. Without a server, the service allows none, and
        the worker ends any that a server named before held (``Sweeps.orphans``): a retry then
        gets what the request would get."""
        if self._rooms is None:
            raise DropInUnavailable("the service does not allow Drop In")
        return self._rooms

    async def _end_pending(self, drop_in_id: UUID) -> None:
        try:
            async with self._store.transaction() as store:
                found = await store.drop_in(drop_in_id)
                if found is not None and found.state is State.PENDING:
                    await store.end(drop_in_id, EndReason.ERROR, now())
        except Exception:
            log.warning(
                "a Drop In whose request failed could not be ended: the sweep ends it",
                extra={"drop_in": str(drop_in_id)},
                exc_info=True,
            )


def _seen(drop_in: DropIn | None, home_id: UUID, person: Person) -> DropIn:
    """``drop_in``, if ``person`` may end and read it: a record or one under way, of their
    home, that they dropped in, or of a home that they manage."""
    if (
        drop_in is None
        or drop_in.home_id != home_id
        or drop_in.state not in (State.LIVE, State.ENDED)
        or not (person.owns or drop_in.member_id == person.member_id)
    ):
        raise NotFound("no such Drop In among the person's")
    return drop_in


def _refusal(reply: Reply) -> Exception:
    """The problem that the device's refusal, or why its session could not take the request,
    makes (the app API 1.17, Dropping in)."""
    match reply:
        case Reply.NOT_ALLOWED:
            return DropInNotAllowed("the device does not allow a Drop In now")
        case Reply.BUSY:
            return DeviceBusy("the device is in another conversation")
        case Reply.UNSUPPORTED:
            return DropInUnavailable("the device takes no Drop In")
        case Reply.NOT_CONNECTED:
            return DeviceNotConnected("the device's control channel is not open")
        case _:
            # An error that the app API does not name.
            return DeviceFailed("the device's answer could not be taken")

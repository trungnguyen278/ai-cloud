# SPDX-License-Identifier: MIT
"""The devices' control channels: each connection's session, from the device's hello to its
end, and what a replica of the api does for the sessions it holds (the cloud link 3.15,
platform/protocols/cloud/README.md; docs/decisions/0011-control-channels.md,
docs/decisions/0013-resuming-sessions.md, docs/decisions/0014-updates.md,
docs/decisions/0015-update-notices-and-requests.md and docs/decisions/0021-livekit-rooms.md).

A connection opens once the device's access token verifies and the registry holds the
device, within what a replica takes from all devices and what it takes from each
(docs/decisions/0012-what-one-device-can-exhaust.md): an attempt without a valid token
spends none of it. Its session starts with the two
hellos: the device's says what it is and how its updates go, which the registry keeps, and
the connection becomes the device's newest in the presence, which every replica reads. A
session then ends with a ``bye``, from either side, or when its connection is lost or falls
silent. A hello below the lowest version that the cloud allows, of the link or of the
device's software, gets ``bye`` ``update_required`` instead, once the registry kept it. In a session
of 3.12, the cloud's hello gives back the owner's choices that it keeps of those that the
device's names as its defaults, for it lost its data (A device that lost its data), and in one
of 3.15 its Drop In setting, when the device's names it a default (Drop In).

Whatever may end a session elsewhere, the device's removal, its home's deletion or a newer
connection, sends a hint that reaches every replica, at most once. A replica checks the
connections it holds of that device against the registry and the presence, and does so for
all of them every ``check_interval``: so a lost hint delays a ``bye``, and never loses one.
That check also ends with ``bye`` ``update_required`` the sessions that a raised lowest
refuses, and a hello reads the lowests again once its session is held, which the check sees
from then on: a lowest applies to every session within ``check_interval`` of its change.

A device leaves its home before its factory reset, in a session of 3.2: the cloud removes it
as removing it in the app does, then ends the session with ``bye`` ``left`` (leave; ai-platform
ADR-0015). The hint that the removal sends ends the device's other connections, not this one.

A session outlives its connection (Resuming a session). Its connection keeps its numbers and
what it sent, and holds its record in Redis, which every replica reads. A connection lost, or
gone silent, gives it up for ``resume_window``; a ``bye``, or a close that its sender would
cause again, ends it for good. A newer connection whose hello resumes it claims it: the older
one, wherever it is held, hears of it as of any newer connection, handles nothing more, hands
the session over and closes with 4000, "taken over", and no ``bye``. Only then does the newer
one answer, with the last number handled, and send again what the device has not received.

In a session of 3.9, the cloud tells the device of the release that its channel's file offers
it, after each hello and once it learns of the release, within ``check_interval``: each
version once a session, which the session's record keeps. It relays the owner's update
requests to the session wherever a replica holds it: the request goes to every replica, the
one that holds the connection that the presence names sends it, numbered, and sends the
device's answer back to the replica that asked, which waits ``device_answer_timeout`` for it.

The cloud reads what a device offers, its catalogue of capabilities, once each connection
opens, and again whenever the device says that it changed (EXT-4), and keeps it for what acts on
the device (docs/decisions/0035-the-assistant-acts-on-its-device.md).

In a session of 3.15 with conversations, the cloud opens a Drop In as such a request: a
conversation.start, which the device answers only to refuse it (Drop In). The session then
holds that conversation, as it holds the one that a hello names and the cloud holds; the
module that opened it keeps it, and says when it ended. A check sends the end of each that the
cloud ended meanwhile, with its reason, or ``lost`` for one that the cloud no longer knows, and
ends ``not_allowed`` the one of a device that its home no longer holds, before its ``bye``
(Conversations, Ending; the app API 1.17, Removing a device). A hello settles the conversation
that it names, and the one that it leaves out, as The session, hello: The conversation says.
"""

import asyncio
import contextlib
import dataclasses
import logging
import uuid
from collections import deque
from collections.abc import Collection, Coroutine
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from ai_cloud.devices.domain import capabilities, link
from ai_cloud.devices.domain.capabilities import Catalogue, read_catalogue
from ai_cloud.devices.domain.conversations import Opened, Refused, Requested
from ai_cloud.devices.domain.errors import (
    DeviceTimedOut,
    RateLimited,
    Unauthenticated,
    Unavailable,
)
from ai_cloud.devices.domain.link import (
    CONVERSATION_START,
    Bye,
    Claim,
    Close,
    Closed,
    Code,
    DeviceHello,
    EndReason,
    Handing,
    Keeping,
    Message,
    Number,
    Record,
    Unanswerable,
)
from ai_cloud.devices.domain.model import Choices, Kept, Opening, Reported
from ai_cloud.devices.domain.requests import (
    Answered,
    DeviceRequest,
    Relayed,
    Replied,
    Reply,
    refused,
)
from ai_cloud.devices.ports import (
    Channel,
    Conversations,
    Hints,
    Lowests,
    Presence,
    Relay,
    Releases,
    Sessions,
    Store,
)
from ai_cloud.devices.service.devices import DeviceTokens, forget_sessions, hint
from ai_cloud.devices.settings import LinkSettings
from ai_cloud.shared.protocols import Schema, protocol_schema
from ai_cloud.shared.rates import RateLimiter, RatesUnavailable, TokenBucket

log = logging.getLogger(__name__)

# How a session ended, besides the reasons of the cloud's bye.
RECONNECT = "reconnect"  # the cloud went away, and asked the device to connect again
CLOSED = "closed"  # the connection was lost, or the device closed it
TOO_BIG = "too_big"  # a message too large closed the connection, as invalid_message would
DEVICE_BYE = "bye"  # the device ended the session
SILENT = "silent"  # nothing came for three ping intervals
STALLED = "stalled"  # nothing the cloud sent could leave for three ping intervals
FLOODED = "flooded"  # frames below the session broke the link's rules for them, and closed it
INVALID_TEXT = "invalid_text"  # text that was no UTF-8 closed the connection
INVALID_FRAME = "invalid_frame"  # a frame past WebSocket's own rules closed the connection
TAKEN_OVER = "taken_over"  # a newer connection of the device resumed the session
# The ends that leave the session to resume: the others end it for good (Resuming a session).
PAUSES = frozenset({CLOSED, SILENT, STALLED, RECONNECT, TAKEN_OVER})
# Why a resume got a new session, besides those that its claim says (Claim).
OUT_OF_RANGE = "received"  # the device received what the cloud did not send, or kept no more
NOT_HANDED = "not_handed"  # the connection that held it did not hand it over in time


class Links:
    """The control channels that this replica of the api holds."""

    def __init__(
        self,
        *,
        settings: LinkSettings,
        leeway: float,
        tokens: DeviceTokens,
        store: Store,
        presence: Presence,
        sessions: Sessions,
        hints: Hints,
        connection_rate: RateLimiter,
        lowests: Lowests,
        releases: Releases,
        relay: Relay,
        answer_timeout: float,
        conversations: Conversations,
    ) -> None:
        """``releases`` are those that the channels offer, of which the sessions tell their
        devices; ``relay`` carries the update requests between the replicas, of which one
        waits ``answer_timeout`` seconds for the device's answer; ``conversations`` are those
        that the cloud holds, which the modules that open them keep."""
        self.settings = settings
        self.schema: Schema = protocol_schema(link.PROTOCOL, "from_device")
        self._leeway = leeway
        self._tokens = tokens
        self._store = store
        self._presence = presence
        self.records = sessions
        self._hints = hints
        self._connection_rate = connection_rate
        self._lowests = lowests
        self.releases = releases
        self._relay = relay
        self.answer_timeout = answer_timeout
        self._conversations = conversations
        # The ends of conversations that the devices sent here and that could not be kept
        # yet, by device and conversation, which each check tries again.
        self._unrecorded: dict[tuple[UUID, UUID], str] = {}
        # The update requests asked from here, by their identifier, until their reply comes.
        self._replies: dict[UUID, asyncio.Future[Replied]] = {}
        # Connections this replica takes, from all devices together.
        self._connections = TokenBucket(settings.connect_rate, settings.connect_burst)
        # The sessions held here, by device: one, or two while a newer one replaces another.
        self._sessions: dict[UUID, set[Session]] = {}
        # What this replica takes from each device, kept until it is whole again.
        self._budgets: dict[UUID, Budget] = {}
        # The hellos waiting for a session of their device to be handed over, woken by hints.
        self._waiting: dict[UUID, set[asyncio.Event]] = {}
        self._checks: set[asyncio.Task[None]] = set()
        self._stopping = False
        # Set while no session is held here, its presence forgotten.
        self._drained = asyncio.Event()
        self._drained.set()

    async def open(self, access_token: str | None) -> Opening:
        """A connection for the device whose access token this is, if the registry still
        holds it under the registration that the token was issued for. ``Unauthenticated``
        otherwise; ``RateLimited`` while the device connects too often; ``Unavailable`` once
        this replica goes away, also while the registry was read, while the device's count
        cannot be read, and with when to try again while it takes no more connections.

        The token's signature comes first, which needs no I/O: what the cloud counts, an
        attempt without a valid token never spends, so that no flood of them refuses a
        device. The device's own count comes before the replica's, which a device past its
        own then spends neither (ADR-0012)."""
        if self._stopping:
            raise Unavailable("this replica is going away")
        if access_token is None:
            raise Unauthenticated("a bearer access token is needed")
        holder = self._tokens.authenticate(access_token)
        try:
            wait = await self._connection_rate.wait(str(holder.device_id))
        except RatesUnavailable:
            raise Unavailable("the cloud cannot count connections now") from None
        if wait > 0:
            raise RateLimited(wait)
        wait = self._connections.take_now()
        if wait > 0:
            raise Unavailable("the cloud takes no more connections for now", wait)
        async with self._store.transaction() as store:
            device = await store.device(holder.device_id)
        if device is None:
            raise Unauthenticated("the device is not registered")
        # A token issued before the device's registration was for the one removed before it.
        # Replicas' clocks may differ by the leeway, as they may for any token.
        if holder.issued + self._leeway < device.create_time.timestamp():
            raise Unauthenticated("the token is older than the device's registration")
        if self._stopping:
            raise Unavailable("this replica is going away")
        return Opening(device.id, device.home_id, device.create_time)

    async def serve(self, channel: Channel, opening: Opening) -> None:
        """Hold the session of a connection that ``open`` let open, until it ends. One that
        begins once this replica goes away closes before its hello, as those it held then do.
        Nothing the device sends raises here: what the session cannot carry ends it."""
        session = Session(self, channel, opening)
        held = self._sessions.setdefault(opening.device_id, set())
        held.add(session)
        self._drained.clear()
        if self._stopping:
            session.end(RECONNECT)
        ended = CLOSED
        try:
            ended = await session.run()
        finally:
            session.finished = True
            try:
                if session.established:
                    # Within its end's close_timeout too: uvicorn cuts the connection
                    # only once this returns.
                    await self._forget(session, by=session.closing_by())
            finally:
                held.discard(session)
                if not held and self._sessions.get(opening.device_id) is held:
                    del self._sessions[opening.device_id]
                if not self._sessions:
                    self._drained.set()
                log.info(
                    "a device's control channel closed",
                    extra={"device": str(session.device_id), "ended": ended, **session.about()},
                )

    async def establish(self, session: Session, hello: DeviceHello) -> Bye | None:
        """Keep what ``hello`` says of the device, if the registry still holds it under the
        registration its connection opened with; then, if the cloud allows its versions, give
        the connection its session, the one that ``hello`` resumes if the cloud can resume it,
        or a new one, and note the connection as the device's newest. Why the cloud refuses
        the hello otherwise: ``revoked`` for a device that the registry no longer holds, and
        ``update_required`` for one that it keeps, but whose versions are below the lowest. A
        connection that this one replaces hears of it."""
        described = hello.description
        async with self._store.transaction() as store:
            choices = await store.describe(
                session.device_id,
                session.registered,
                described,
                (link.MAJOR, hello.minor),
                hello.reported,
            )
        if choices is None:
            return Bye.REVOKED
        allowed = await self._lowests.allowed([(described.kind, described.model)])
        if link.required(allowed, (link.MAJOR, hello.minor), described):
            return Bye.UPDATE_REQUIRED
        resumed = None if hello.resume is None else await self._resume(session, hello)
        if resumed is Claim.SUPERSEDED:
            # A newer connection of the device claimed the session meanwhile: it goes on there.
            session.end(TAKEN_OVER)
            return None
        record = resumed or Record(
            uuid.uuid7(),
            session.device_id,
            session.registered,
            hello.terms,
            hello.session_minor,
            # The cloud holds conversations as the device does (ai-cloud's ADR-0031, decision
            # 4): a term of the session, which a hello that resumes it keeps.
            conversations=hello.conversations,
        )
        # The session's version, which a resume keeps: the app reads by it what the device
        # reports and what it can be asked, and the registry holds nothing of the hello that
        # a device.changed of it cannot carry, since nothing in the session corrects it (the
        # cloud link 3.18, The session, hello: A resuming hello; ai-platform's ADR-0035).
        async with self._store.transaction() as store:
            await store.keep_session(
                session.device_id,
                session.registered,
                (link.MAJOR, record.minor),
                link.carried(record.minor),
            )
        if resumed is None:
            await self.records.start(record, session.connection)
        session.begin(record, hello, choices, resumed=resumed is not None)
        # A newer connection's claim may have come before this one held the session, and its
        # hint with it: what it would have found, this finds.
        kept = await self.records.keep([(session.device_id, session.connection, record.session)])
        match kept[session.connection]:
            case Keeping.TAKEN:
                session.end(TAKEN_OVER)
            case Keeping.REPLACED:
                # A newer session of the device began meanwhile: the presence is its own.
                session.end(Bye.REPLACED)
                return None
        if session.ending is None:
            await self._settle_hello(session, hello)
        replaced = await self._presence.arrive(session.device_id, session.connection)
        session.established = True
        if replaced is not None:
            await hint(self._hints, [session.device_id])
        # A lowest raised since this hello's was read reached no check that ran meanwhile,
        # for the session was not held yet: what such a check would have ended, this ends.
        await self._check_versions([session])
        return None

    async def _settle_hello(self, session: Session, hello: DeviceHello) -> None:
        """Settle the conversations of ``session`` as its ``hello`` leaves them, before the
        cloud's hello (The session, hello: The conversation). The conversation that it names,
        the session holds if the cloud holds it; the cloud's hello is followed by its end
        otherwise, for the reason that it ended, or ``lost`` if the cloud does not know it,
        unless the cloud's own end of it is among what the session sends again. The one that
        the cloud holds and the hello leaves out, the session holds if its start is among
        what it sends again; one that the device joined, the device ended while its control
        channel was down, and the cloud ends it with ``error``, sending nothing; one that it
        has not joined, the request that opens it ends, once its device answers or its time
        runs out."""
        kept = session.unreceived
        ended = link.ended(kept)
        started = link.starts(kept)
        current = await self._conversations.current(session.device_id)
        named = hello.conversation
        if named is not None and named not in ended:
            if current is not None and current.conversation == named:
                session.hold(named, started.get(named), drop_in=current.drop_in)
            else:
                reason = (await self._conversations.held([named])).get(named)
                session.end_after_hello(named, reason or EndReason.LOST)
        if current is None or current.conversation == named:
            return
        if current.conversation in started and current.conversation not in ended:
            session.hold(
                current.conversation, started[current.conversation], drop_in=current.drop_in
            )
        elif current.started:
            await self._conversations.end(session.device_id, current.conversation, EndReason.ERROR)

    async def _settle_conversations(
        self, sessions: Collection[Session], revoked: Collection[Session] = ()
    ) -> None:
        """End on the cloud link the conversations that ``sessions`` hold and that the cloud
        ended meanwhile, each for the reason that it ended, or ``lost`` if the cloud no
        longer knows it; and end those of ``revoked``, whose device its home no longer holds,
        whatever the cloud knows of them: a Drop In ``not_allowed`` (Drop In, Ending) and
        another ``error``, which the cloud keeps so before the session sends it. A keep that
        fails leaves the conversation to the module that opened it, which finds it so. Each
        is the one that its session held as the cloud read, while the session still holds
        it: one that the session came to hold meanwhile, the next check reads, and a revoked
        session holds none (``Session.revoked``)."""
        holding = {
            session: session.conversation
            for session in sessions
            if session.conversation is not None
        }
        if not holding:
            return
        held = await self._conversations.held(list(holding.values()))
        for session, conversation in holding.items():
            if session.conversation != conversation:
                # Ended, or left for another, as the cloud read: the next check reads what the
                # session holds now.
                continue
            if session in revoked:
                # Whatever the cloud knows of it, for it forgets what it keeps of a device that
                # left its home (the cloud link, leave). not_allowed is a Drop In's: the cloud
                # link names no other reason for another conversation whose device left its
                # home than "anything else".
                removed = EndReason.NOT_ALLOWED if session.drop_in else EndReason.ERROR
                try:
                    await self._conversations.end(session.device_id, conversation, removed)
                except Exception:
                    log.warning(
                        "the end of a removed device's conversation could not be kept",
                        exc_info=True,
                        extra={"device": str(session.device_id), **session.about()},
                    )
                session.end_conversation(conversation, removed)
            elif conversation not in held:
                session.end_conversation(conversation, EndReason.LOST)
            elif (reason := held[conversation]) is not None:
                session.end_conversation(conversation, reason)

    async def conversation_ended(self, session: Session, conversation: UUID, reason: str) -> None:
        """Keep that the device of ``session`` ended ``conversation``, which the session held,
        for ``reason``: an end that cannot be kept now, each check tries again."""
        self._unrecorded[session.device_id, conversation] = reason
        await self._record_ends()

    async def open_conversation(self, requested: Requested) -> Opened | Refused:
        """Open the conversation that a device's session asks for, or say why not."""
        return await self._conversations.open(requested)

    async def left(self, session: Session, conversation: UUID) -> None:
        """End ``error`` the ``conversation`` that ``session`` held as its device asked for
        another, if its device had it: one that it has not taken yet, it refuses, and the
        module that opened it ends it then."""
        current = await self._conversations.current(session.device_id)
        if current is not None and current.conversation == conversation and current.started:
            await self._conversations.end(session.device_id, conversation, EndReason.ERROR)

    async def forsake(self, session: Session, conversation: UUID) -> None:
        """End ``error`` the ``conversation`` that the cloud opened for ``session`` once a check
        found its device gone from its home, which the session does not hold: a failure
        leaves it to the module that opened it, which finds it so."""
        try:
            await self._conversations.end(session.device_id, conversation, EndReason.ERROR)
        except Exception:
            log.warning(
                "the end of a removed device's conversation could not be kept",
                exc_info=True,
                extra={"device": str(session.device_id), **session.about()},
            )

    async def settle_removed(self, session: Session) -> None:
        """End the conversation that ``session`` holds, whose device left its home, before its
        bye: a failure leaves it to the module that opened it, which finds it so."""
        try:
            await self._settle_conversations([session], revoked=[session])
        except Exception:
            log.warning(
                "the conversation of a device that left could not be ended",
                exc_info=True,
                extra={"device": str(session.device_id), **session.about()},
            )

    async def _record_ends(self) -> None:
        """Keep the ends that the devices sent here and that could not be kept yet. A session's
        end and the check's run this at once: each takes an end before it keeps it, so that the
        other passes it by, and gives it back if it cannot keep it, or is cancelled meanwhile,
        as a session's task is when its device leaves."""
        for key in list(self._unrecorded):
            reason = self._unrecorded.pop(key, None)
            if reason is None:
                continue
            device_id, conversation = key
            try:
                await self._conversations.ended(device_id, conversation, reason)
            except Exception:
                self._unrecorded.setdefault(key, reason)
                log.warning(
                    "the end of a device's conversation could not be kept: the next check "
                    "tries again",
                    exc_info=True,
                    extra={"device": str(device_id)},
                )
                return
            except BaseException:
                # A cancel: the next check keeps it, which is harmless if this one did, since
                # an end is kept once, and the cancel goes on.
                self._unrecorded.setdefault(key, reason)
                raise

    async def report(self, session: Session, reported: Reported) -> None:
        """Keep what the device's ``device.changed`` in ``session`` ``reported``, if the
        registry still holds it under the registration its connection opened with: if it does
        not, the next check ends the session."""
        async with self._store.transaction() as store:
            await store.report(session.device_id, session.registered, reported)

    async def keep_capabilities(self, session: Session, catalogue: Catalogue) -> None:
        """Keep ``catalogue`` as what the device of ``session`` offers, as ``report`` keeps what
        it reported."""
        async with self._store.transaction() as store:
            await store.keep_capabilities(
                session.device_id, session.registered, catalogue.definitions
            )

    async def _resume(self, session: Session, hello: DeviceHello) -> Record | Claim | None:
        """The session that ``hello`` resumes, if the cloud can resume it, once the connection
        that held it, if one still does, handed it over; None for a new one (Resuming a
        session). Only a session of the device, under the registration its connection opened
        with (SEC-6), with the terms of its first hello and a version the cloud still speaks,
        that kept all that the device has not received. ``SUPERSEDED`` if a newer connection of
        the device claimed it meanwhile."""
        resume = hello.resume
        assert resume is not None
        woken = asyncio.Event()
        waiting = self._waiting.setdefault(session.device_id, set())
        waiting.add(woken)
        try:
            claimed = await self.records.claim(
                session.device_id,
                session.connection,
                resume.session,
                session.registered,
                hello.terms,
                link.MINOR,
            )
            if claimed is Claim.WAITING:
                # The connection that holds it hears of it as of any newer one.
                await hint(self._hints, [session.device_id])
                claimed = await self._taken(session, hello, woken)
        finally:
            waiting.discard(woken)
            if not waiting and self._waiting.get(session.device_id) is waiting:
                del self._waiting[session.device_id]
        if claimed is Claim.SUPERSEDED:
            return claimed
        if isinstance(claimed, Record):
            if claimed.sent - len(claimed.kept) <= resume.received <= claimed.sent:
                return claimed
            claimed = OUT_OF_RANGE
        log.info(
            "a device's session could not be resumed: it gets a new one",
            extra={"device": str(session.device_id), "why": str(claimed)},
        )
        return None

    async def _taken(
        self, session: Session, hello: DeviceHello, woken: asyncio.Event
    ) -> Record | Claim | str:
        """The session that ``hello`` claimed, once the connection that held it handed it
        over, as a hint about the device says, within ``takeover_timeout``: a lost hint is
        made up for at its end, whose try withdraws the claim. Why not otherwise."""
        assert hello.resume is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.settings.takeover_timeout
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout_at(deadline):
                    await woken.wait()
            woken.clear()
            last = loop.time() >= deadline
            taken = await self.records.take(
                session.device_id,
                session.connection,
                hello.resume.session,
                session.registered,
                hello.terms,
                last=last,
            )
            if taken is not Claim.WAITING:
                return taken
            if last:
                return NOT_HANDED

    async def give_up(
        self, session: Session, record: Record, *, pause: bool, by: float
    ) -> Handing | None:
        """Give up ``record``, the session of ``session`` as it ends, by the loop's time
        ``by``: after a pause, to the newer connection that claimed it, which hears of it, or
        for ``resume_window``; for good otherwise. How it went, after a pause. What Redis has
        not answered by then raises ``TimeoutError``, and the record lapses."""
        async with asyncio.timeout_at(by):
            if not pause:
                await self.records.end(record.device_id, session.connection, record.session)
                return None
            handing = await self.records.hand(record, session.connection)
        if handing is Handing.HANDED:
            # Handed all the same: a hint that does not leave in time leaves the newer
            # connection to find it at its last try.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout_at(by):
                    await hint(self._hints, [record.device_id])
        return handing

    async def remove(self, session: Session) -> bool:
        """Remove the device of ``session`` from its home, as removing it in the app does, if
        the registry still holds it under the registration the session opened with; whether
        it did. The cloud forgets its key and its session, and the device's other connections
        hear of it."""
        async with self._store.transaction() as store:
            # The home first, then the device's first answers and the device itself, as the
            # app's removal and a home's deletion take them.
            await store.hold_home(session.home_id)
            device = await store.device(session.device_id)
            if device is None or device.create_time != session.registered:
                # Removed meanwhile, and maybe registered again: no longer this session's.
                return False
            # False if its home's deletion, which does not hold the home, came first.
            removed = await store.remove_device(session.home_id, session.device_id)
        if removed:
            log.info(
                "a device left its home",
                extra={"home": str(session.home_id), "device": str(session.device_id)},
            )
            await forget_sessions(self.records, [session.device_id])
            await hint(self._hints, [session.device_id])
        return removed

    def budget(self, device_id: UUID) -> Budget:
        """What this replica takes from ``device_id``, which its sessions here share: one
        that connects again finds it as its last connection left it."""
        budget = self._budgets.get(device_id)
        if budget is None:
            budget = self._budgets[device_id] = Budget(self.settings)
        return budget

    async def run(self, stop: asyncio.Event) -> None:
        """Hear the hints and the update requests, and check the connections held here every
        ``check_interval``, until ``stop`` is set. Then wait, up to ``close_timeout``, for the
        sessions still ending to forget their presence, such as those the server cut short as
        it stopped: what is closed after this, such as Redis, would otherwise leave it to
        lapse."""
        try:
            async with asyncio.TaskGroup() as tasks:
                listening = tasks.create_task(self._listen())
                hearing = tasks.create_task(self._hear_requests())
                checking = tasks.create_task(self._check_every())
                await stop.wait()
                listening.cancel()
                hearing.cancel()
                checking.cancel()
        finally:
            for check in list(self._checks):
                check.cancel()
            await asyncio.gather(*self._checks, return_exceptions=True)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self.settings.close_timeout):
                    await self._drained.wait()

    async def going_away(self) -> None:
        """Refuse new connections, and ask each device connected here to connect again, to
        another replica or to this one restarted (the cloud link, Staying connected): its
        session sends ``reconnect`` and nothing more."""
        self._stopping = True
        sessions = self._held()
        for session in sessions:
            session.end(RECONNECT)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self.settings.close_timeout):
                for session in sessions:
                    await session.closed.wait()

    # Checking the connections held here.

    async def _listen(self) -> None:
        while True:
            try:
                async for device_id in self._hints.listen():
                    # A hello that resumes the device's session may wait for its hand-over.
                    for woken in self._waiting.get(device_id, ()):
                        woken.set()
                    held = self._sessions.get(device_id)
                    if held:
                        self._spawn(self._check(list(held)))
            except Exception:
                log.warning(
                    "the devices' hints cannot be heard: their checks find what they would say",
                    exc_info=True,
                )
            await asyncio.sleep(self.settings.check_interval)

    async def _check_every(self) -> None:
        while True:
            await asyncio.sleep(self.settings.check_interval)
            self._sweep()
            await self._record_ends()
            try:
                await self._check(self._held())
            except Exception:
                log.warning("the control channels could not be checked", exc_info=True)
            try:
                # What the cloud learned of the channels' files since the last check.
                for session in self._held():
                    session.notice()
            except Exception:
                log.warning("the devices could not be told of their releases", exc_info=True)

    def _sweep(self) -> None:
        """Forget the budgets of the devices that hold no session here, once they are whole:
        a new one would be the same."""
        for device_id, budget in list(self._budgets.items()):
            if device_id not in self._sessions and budget.full():
                del self._budgets[device_id]

    async def _check(self, sessions: Collection[Session]) -> None:
        """End those of ``sessions`` whose device the registry no longer holds under the
        registration their connection opened with, with ``bye`` ``revoked``; those whose
        session a newer connection of the device resumes, which hand it over and close with
        4000; those whose connection a newer one of the device replaced, with ``bye``
        ``replaced``; and those whose versions are below the lowest that the cloud allows,
        with ``bye`` ``update_required``. The sessions that their connections hold last
        another lease. Before all that, the conversations that the sessions hold and the cloud
        ended go, and those of the devices that the registry no longer holds."""
        if not sessions:
            return
        async with self._store.transaction() as store:
            registered = await store.registrations({session.device_id for session in sessions})
        revoked = [
            session
            for session in sessions
            if registered.get(session.device_id) != session.registered
        ]
        for session in revoked:
            session.revoked = True
        # The conversations first, whose ends come before a bye: the next check tries again
        # what this one could not read.
        try:
            await self._settle_conversations(sessions, revoked=revoked)
        except Exception:
            log.warning("the devices' conversations could not be checked", exc_info=True)
        standing: list[Session] = []
        for session in sessions:
            if registered.get(session.device_id) != session.registered:
                # One whose leave removes its device ends as the leave says, after it.
                if not session.leaving:
                    session.end(Bye.REVOKED)
            elif session.established:
                standing.append(session)
        holding = [session for session in standing if session.holding]
        kept = await self.records.keep(
            [(session.device_id, session.connection, session.id) for session in holding]
        )
        for session in holding:
            match kept[session.connection]:
                case Keeping.TAKEN:
                    session.end(TAKEN_OVER)
                case Keeping.REPLACED:
                    session.end(Bye.REPLACED)
        replaced = await self._presence.keep(
            [(session.device_id, session.connection) for session in standing]
        )
        for session in standing:
            if (session.device_id, session.connection) in replaced:
                session.end(Bye.REPLACED)
            elif session.finished:
                # It closed while its presence was kept, which may have noted it again.
                await self._forget(session)
        await self._check_versions(standing)

    async def _check_versions(self, sessions: Collection[Session]) -> None:
        """End with ``bye`` ``update_required`` those of ``sessions`` whose hello the cloud
        would refuse now, under a lowest raised since (Update required). One whose leave is
        in hand ends as the leave says: a leave that fails leaves it to the next check."""
        hellos = [
            (session, session.hello)
            for session in sessions
            if session.hello is not None and not session.leaving
        ]
        if not hellos:
            return
        allowed = await self._lowests.allowed(
            {(hello.description.kind, hello.description.model) for _, hello in hellos}
        )
        for session, hello in hellos:
            if link.required(allowed, (link.MAJOR, hello.minor), hello.description):
                session.end(Bye.UPDATE_REQUIRED)

    async def _forget(self, session: Session, by: float | None = None) -> None:
        """Leave the presence of ``session``, which closed, by the loop's time ``by`` if
        given."""
        try:
            async with asyncio.timeout_at(by):
                await self._presence.leave(session.device_id, session.connection)
        except Exception:
            # Its presence lapses after presence_ttl, as a stopped replica's does.
            log.warning("a closed connection's presence stays until it lapses", exc_info=True)

    def _held(self) -> list[Session]:
        return [session for held in self._sessions.values() for session in held]

    # Update requests.

    async def ask(
        self, device_id: UUID, connection: UUID, request: DeviceRequest, *, by: float | None = None
    ) -> Replied:
        """Relay ``request`` to the session of ``device_id`` that ``connection`` holds, on
        whichever replica holds it; the answer that comes back. ``DeviceTimedOut`` if none
        comes by the loop's time ``by``, or within ``answer_timeout`` if not given: the
        device's answer, should it come later, still sets its updates."""
        relayed = Relayed(uuid.uuid7(), device_id, connection, request, self._relay.address)
        loop = asyncio.get_running_loop()
        reply: asyncio.Future[Replied] = loop.create_future()
        self._replies[relayed.id] = reply
        try:
            async with asyncio.timeout_at(loop.time() + self.answer_timeout if by is None else by):
                await self._relay.ask(relayed)
                return await reply
        except TimeoutError:
            raise DeviceTimedOut("the device did not answer in time") from None
        finally:
            del self._replies[relayed.id]

    def answer(self, relayed: Relayed, replied: Replied) -> None:
        """Send ``replied`` to ``relayed`` back to the replica that asked, without waiting."""
        self._spawn(self._answer(relayed, replied))

    async def _answer(self, relayed: Relayed, replied: Replied) -> None:
        try:
            await self._relay.answer(relayed, replied)
        except Exception:
            log.warning(
                "an update request's reply could not be relayed: its asker stops waiting",
                exc_info=True,
                extra={"device": str(relayed.device_id)},
            )

    async def _hear_requests(self) -> None:
        while True:
            try:
                async for heard in self._relay.listen():
                    if isinstance(heard, Answered):
                        reply = self._replies.get(heard.id)
                        if reply is not None and not reply.done():
                            reply.set_result(heard.replied)
                    else:
                        self._take_request(heard)
            except Exception:
                log.warning(
                    "the update requests cannot be heard: those asked meanwhile time out",
                    exc_info=True,
                )
            await asyncio.sleep(self.settings.check_interval)

    def _take_request(self, relayed: Relayed) -> None:
        """Send ``relayed`` in the session that its connection holds, if this replica holds
        that connection; answer at once if the session cannot take it."""
        for session in self._sessions.get(relayed.device_id, ()):
            if session.connection == relayed.connection:
                if relayed.request.type == CONVERSATION_START and session.conversation is not None:
                    # The conversation that it holds may have ended meanwhile, as the next
                    # check would find: the device is busy only while it has not.
                    self._spawn(self._start(session, relayed))
                else:
                    self._send_request(session, relayed)
                return

    async def _start(self, session: Session, relayed: Relayed) -> None:
        try:
            await self._settle_conversations([session])
        finally:
            self._send_request(session, relayed)

    def _send_request(self, session: Session, relayed: Relayed) -> None:
        reply = session.ask(relayed)
        if reply is not None:
            self.answer(relayed, Replied(reply, sent=False))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._checks.add(task)
        task.add_done_callback(self._checked)

    def _checked(self, task: asyncio.Task[None]) -> None:
        self._checks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning(
                "a device's connections could not be checked: the next check will",
                exc_info=task.exception(),
            )


class Session:
    """One connection's session: the device's hello and the cloud's, then what each sends,
    until one side ends it or the connection is lost.

    Three tasks carry it once open, as the robot's do on its side: one reads, at the rate the
    cloud takes, numbers each message, answers pings at once and queues the rest; one handles
    what is queued; one writes, in order, what the session sends. The rate counts every
    message, the hello and pings included, and the characters of its text, before it is
    read: reading costs as much as the text is long. It is the device's, which its sessions
    on this replica share. Up to the backlog wait their turn, past which the cloud drops what
    comes. A device that takes nothing for three ping intervals seems gone, as one that sends
    nothing does: what waits for it is then bounded by the rate.

    The connection holds its session, a new one or the one its hello resumes, until it ends:
    the last number taken from the device, and the last one handled, which its pongs say; and
    what it sent that the device has not said it received, up to ``replay``. A session that
    pauses, its connection lost, silent or taken over, handles the message in hand, if any,
    and nothing more, then gives up all that for the device to resume it. A dropped message
    counts as handled: the cloud answered it, or the burst it came in, with ``rate_limited``.
    """

    def __init__(self, links: Links, channel: Channel, opening: Opening) -> None:
        self._links = links
        self._settings = links.settings
        self._channel = channel
        self.device_id = opening.device_id
        self.home_id = opening.home_id
        self.registered = opening.registered
        # This connection, as the presence names it: a session may outlive it.
        self.connection = uuid.uuid7()
        self.id: UUID | None = None
        self.hello: DeviceHello | None = None
        # The session's version, which its first hello set, and whether this hello resumed it.
        self.minor = 0
        self.resumed = False
        # Its owner's choices that the hello asks back, those that the cloud keeps.
        self._choices = Kept()
        self.established = False
        # Set once the session is over, its connection closed.
        self.finished = False
        # Set while the device's leave removes it: the session then ends as the leave says.
        self.leaving = False
        # Set once a check finds that the device's home no longer holds it, before the
        # conversations that the session holds end: a conversation opened since, the session
        # does not hold.
        self.revoked = False
        # Why the cloud ends the session, once it does: its bye's reason, or reconnect; and
        # what its bye says of it, if anything.
        self.ending: str | None = None
        self._farewell: str | None = None
        self.closed = asyncio.Event()
        self.taken = 0  # the number of the last message taken from the device
        self.sent = 0  # the number of the last message the cloud sent
        # What the cloud sent that the device has not said it received, as it was sent; and the
        # numbers of the messages taken that wait their turn, the first while it is handled.
        self._kept: deque[str] = deque(maxlen=self._settings.replay)
        self._queued: deque[int] = deque()
        # The session, as this connection holds it once it does, until it gives it up.
        self._record: Record | None = None
        self._settled = False
        # Set once the session pauses, which handles nothing more; while a message is handled;
        # and once one had to be stopped, after which nothing resumes the session.
        self._halted = False
        self._busy = False
        self._torn = False
        # When the session's end must be over, once it began (closing_by).
        self._deadline: float | None = None
        self._ended = asyncio.Event()
        self._outbox: asyncio.Queue[str | Close] = asyncio.Queue()
        self._inbox: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue(
            maxsize=self._settings.backlog
        )
        self._budget = links.budget(self.device_id)
        self._dropping = False
        self._noted: set[str] = set()
        # Set once the cloud's hello is on its way, after which the session sends what it
        # will: notices, and requests.
        self._open = False
        # The versions that the session's notices named, oldest first, up to link.NOTICED.
        self._noticed: list[str] = []
        # The update requests sent, by their number, until they are answered or their asker
        # stops waiting.
        self._asked: dict[int, Relayed] = {}
        # The number of the message that asks for the device's catalogue, until it is answered
        # or the cloud stops waiting; and whether the catalogue changed since.
        self._listing: int | None = None
        self._changed = False
        # Whether the session, resumed, is older than both sides, which ends it once quiet;
        # and the number of the last message taken before the device's first ping on this
        # connection, once it came (_quiet).
        self._older = False
        self._pinged: int | None = None
        # The conversation that the session holds, if any: one that it started, or the one
        # that the device's hello names, which the cloud holds; the number of its
        # conversation.start, while the device may refuse it; and whether it is a Drop In.
        self.conversation: UUID | None = None
        self._starting: int | None = None
        self.drop_in = False
        # The end that follows the cloud's hello, of the conversation that the device's hello
        # names and the cloud does not hold, if any.
        self._after_hello: tuple[UUID, str] | None = None

    def end(self, reason: str, message: str | None = None) -> None:
        """End the session from the cloud's side: with ``bye`` and ``reason``, and
        ``message`` for the device's logs, or with ``reconnect``."""
        if self.ending is None:
            self.ending = reason
            self._farewell = message
            self._ended.set()
        elif self.ending in PAUSES and reason not in PAUSES:
            # Ended for good as it pauses, by the leave in hand or a check: nothing resumes it.
            self.ending, self._farewell = reason, message

    def about(self) -> dict[str, str]:
        """What the logs say of the session."""
        return {} if self.id is None else {"session": str(self.id)}

    @property
    def received(self) -> int:
        """The number of the last message from the device that the cloud handled, as all
        before it: what its pongs, and a hello that resumes the session, say."""
        return self._queued[0] - 1 if self._queued else self.taken

    @property
    def holding(self) -> bool:
        """Whether this connection holds its session, which it keeps until it gives it up."""
        return self._record is not None and not self._settled

    @property
    def has_conversations(self) -> bool:
        """Whether the session has conversations: both hellos said so, the cloud's as the
        session's first hello set it, and the device's, which a hello that resumes it keeps
        (The session, hello)."""
        return (
            self._record is not None
            and self._record.conversations
            and self.hello is not None
            and self.hello.conversations
        )

    def begin(self, record: Record, hello: DeviceHello, choices: Kept, *, resumed: bool) -> None:
        """Hold ``record`` as the session that ``hello`` gets: the one it resumes, with what
        was kept of it, or a new one. What the device says it received, it needs no more. Of
        its owner's ``choices``, which the registry keeps, it needs those that it holds only
        as its defaults."""
        self._record = record
        self.id = record.session
        self.minor = record.minor
        self.hello = hello
        self.resumed = resumed
        self.taken = record.received
        self.sent = record.sent
        self._noticed = list(record.noticed)
        self._choices = Kept(
            choices.update.only(hello.update.defaults) if hello.update else Choices()
        )
        self._older = record.minor < hello.session_minor
        kept = record.kept
        if resumed and hello.resume is not None:
            kept = kept[len(kept) - (record.sent - hello.resume.received) :]
        self._kept.extend(kept)

    @property
    def unreceived(self) -> tuple[str, ...]:
        """What the session sends again after its hello: what the device did not receive."""
        return tuple(self._kept)

    def hold(self, conversation: UUID, starting: int | None, *, drop_in: bool) -> None:
        """Hold ``conversation``, which the cloud holds with the device, and whose
        conversation.start is ``starting``, if the device may still refuse it; ``drop_in`` if
        it is a Drop In."""
        self.conversation, self._starting, self.drop_in = conversation, starting, drop_in

    def end_after_hello(self, conversation: UUID, reason: str) -> None:
        """Follow the cloud's hello with the end of ``conversation``, for ``reason``: the
        device's hello names it, and the cloud does not hold it."""
        self._after_hello = (conversation, reason)

    def end_conversation(self, conversation: UUID, reason: str) -> None:
        """End ``conversation``, which the session holds, on the cloud link, for ``reason``,
        while the session sends: one that pauses leaves it to the hello that resumes it."""
        if self.conversation != conversation or not self._sending:
            return
        self.conversation = self._starting = None
        self._send(link.conversation_end(conversation, reason))
        self._quiet()

    async def run(self) -> str:
        """Hold the session until it ends; how it ended. A session that its connection holds
        is given up as it ends, if nothing did before."""
        try:
            try:
                ended = await self._run()
            except Exception:
                ended = await self._fail()
            await self._settle(ended)
            return ended
        finally:
            self.closed.set()

    async def _settle(self, ended: str) -> Handing | None:
        """Give the session up as it ends, once: for its device to resume it, after a pause
        that stopped no message, and for good otherwise; how it was handed over, after a
        pause. One that cannot be given up lapses, and its device gets a new one."""
        if self._record is None or self._settled:
            return None
        self._settled = True
        record = dataclasses.replace(
            self._record,
            received=self.received,
            sent=self.sent,
            kept=tuple(self._kept),
            noticed=tuple(self._noticed),
        )
        try:
            return await self._links.give_up(
                self, record, pause=ended in PAUSES and not self._torn, by=self.closing_by()
            )
        except Exception:
            log.warning(
                "a device's session could not be given up: it lapses",
                exc_info=True,
                extra={"device": str(self.device_id), **self.about()},
            )
            return None

    async def _fail(self) -> str:
        """End the session after the cloud's own failure: ``bye`` ``error``, then close with
        1011, and the device connects again (The session, bye)."""
        log.exception(
            "a device's session failed", extra={"device": str(self.device_id), **self.about()}
        )
        # The connection may be what failed.
        await self._close(Close.INTERNAL, link.bye(Bye.ERROR), failed=True)
        return str(Bye.ERROR)

    async def _close(
        self, close: Close, bye: dict[str, Any] | None = None, *, failed: bool = False
    ) -> None:
        """Close the connection, after ``bye`` if there is one, within one ``close_timeout``
        for both, as every end of a session does: a device that reads nothing holds neither
        longer, and uvicorn cuts its connection once the application returns (ADR-0012).
        After the cloud's own failure, ``failed``, the close is tried whatever the ``bye``
        met."""
        deadline = self.closing_by()
        missed = Exception if failed else TimeoutError
        if bye is not None:
            with contextlib.suppress(missed):
                async with asyncio.timeout_at(deadline):
                    await self._channel.send(link.encode(bye))
        with contextlib.suppress(missed):
            async with asyncio.timeout_at(deadline):
                await self._channel.close(close)

    def closing_by(self) -> float:
        """When the session's end must be over: one ``close_timeout`` from when it began,
        for the message in hand, giving the session up, the close and leaving its presence
        together, so that a device that reads nothing holds its connection no longer
        (ADR-0012, decision 2)."""
        if self._deadline is None:
            self._deadline = asyncio.get_running_loop().time() + self._settings.close_timeout
        return self._deadline

    async def _run(self) -> str:
        first = await self._first()
        if isinstance(first, str):
            return first
        # The silence is timed from here (Staying connected).
        heard = asyncio.get_running_loop().time()
        if first.type == "bye":
            await self._close(Close.NORMAL)
            return DEVICE_BYE
        hello = link.read_hello(first, self._links.schema)
        if isinstance(hello, Bye):
            return await self._refuse(hello, link.NOT_FIRST if hello is Bye.NO_HELLO else None)
        if isinstance(hello, Unanswerable):
            return await self._refuse(Bye.INVALID_MESSAGE, hello.why)
        try:
            refused = await self._links.establish(self, hello)
        except Exception:
            log.warning("a device's session could not start", exc_info=True)
            return await self._refuse(Bye.ERROR)
        if refused is not None:
            return await self._refuse(refused)
        if self.ending == RECONNECT:
            await self._close(Close.RESTART)
            return RECONNECT
        if self.ending == TAKEN_OVER:
            # Handed over, or claimed by a newer connection before this one held it.
            if self._record is None or await self._settle(TAKEN_OVER) is Handing.HANDED:
                await self._close(Close.TAKEN_OVER)
                return TAKEN_OVER
            return await self._refuse(Bye.REPLACED)
        if self.ending is not None:
            return await self._refuse(Bye(self.ending))
        assert self.id is not None and self.hello is not None and self._record is not None
        log.info(
            "a device's control channel opened",
            extra={"device": str(self.device_id), **self.about(), "resumed": self.resumed},
        )
        hello_back = link.cloud_hello(
            self.id,
            self.minor,
            datetime.now(UTC),
            self._settings.ping_interval,
            self.received if self.resumed else None,
            self._choices,
            # The session's term, as its first hello set it (The session, hello: A
            # resuming hello).
            conversations=self._record.conversations,
        )
        self._outbox.put_nowait(link.encode(hello_back))
        # What the device did not receive, again, in order and with its numbers.
        for text in self._kept:
            self._outbox.put_nowait(text)
        if self._after_hello is not None:
            # The cloud does not hold the conversation that the hello names (_settle_hello).
            self._send(link.conversation_end(*self._after_hello))
        self._open = True
        self.notice()
        self._follow_capabilities()
        return await self._carry(heard)

    @property
    def _sending(self) -> bool:
        """Whether the session sends what the cloud asks of it: once its hello is answered,
        until it ends or pauses."""
        return self._open and self.ending is None and not self._halted and self.holding

    def notice(self) -> None:
        """Tell the device of the release that its channel offers it, if above what it
        reports as available, or it reports none, in a session of 3.9 or later: each version
        once a session (Update notices)."""
        hello = self.hello
        if not self._sending or self.minor < link.CHANNELS_MINOR or hello is None:
            return
        update = hello.update
        if update is None or update.channel is None:
            return
        described = hello.description
        version = self._links.releases.announced(
            update.channel, described.kind, described.model, described.software, update.available
        )
        if version is None or version in self._noticed:
            return
        self._noticed.append(version)
        del self._noticed[: -link.NOTICED]
        self._send({"type": "update.notice", "channel": update.channel, "version": version})

    def _follow_capabilities(self) -> None:
        """Ask the device what it offers, and to say when that changes, which comes first so
        that no change falls between the two (EXT-4). A session that resumes may hold the
        subscription already, or not, if a cloud that asked for none began it: ending it before
        asking leaves one."""
        if self._settings.capabilities == 0 or not self._sending:
            return
        if self.resumed:
            self._send(capabilities.stop_listening())
        self._send(capabilities.listen())
        self._ask_catalogue()

    def _ask_catalogue(self) -> None:
        """Ask for the device's catalogue: one request at a time, so that a device that says it
        changed, however often, is asked no faster than it answers."""
        if self._settings.capabilities == 0 or not self._sending:
            return
        if self._listing is not None:
            self._changed = True
            return
        self._changed = False
        seq = self._listing = self.sent + 1
        self._send(capabilities.ask_catalogue(seq))
        asyncio.get_running_loop().call_later(self._links.answer_timeout, self._listed, seq)

    def _listed(self, seq: int) -> None:
        """Stop waiting for the catalogue that the message ``seq`` asked for, answered or not,
        and ask for it again if it changed since."""
        if self._listing == seq:
            self._listing = None
            if self._changed:
                self._ask_catalogue()

    def ask(self, relayed: Relayed) -> Reply | None:
        """Send the request that ``relayed`` carries, numbered, for the device's answer to go
        back to the replica that asked: None once sent. The reply at once when the session
        cannot take it: ``not_connected`` before the cloud's hello and once it ends or pauses;
        ``unsupported`` for an update request in a session of 3.8 or earlier, or from a device
        whose hello carries no ``update`` (Update requests), and for ``drop_in.configure`` in
        a session of 3.14 or earlier, or from a device whose hello carries no ``drop_in``
        (Drop In), and for a Drop In's conversation.start in a session without conversations
        too, and for ``setup.open`` in a session of 3.15 or earlier, or from a device whose
        hello carries no ``setup`` (Opening set-up). ``busy`` for a conversation.start while
        the session holds another conversation, which the cloud has not ended: it holds the one
        that it starts once sent."""
        if not self._sending:
            return Reply.NOT_CONNECTED
        request = relayed.request
        if not self._takes(request):
            return Reply.UNSUPPORTED
        if request.start is not None and self.conversation is not None:
            return Reply.BUSY
        self._send(request.message())
        self._asked[self.sent] = relayed
        asyncio.get_running_loop().call_later(
            self._links.answer_timeout, self._stopped_waiting, self.sent
        )
        if request.start is not None:
            # A conversation.start that the cloud relays is a Drop In's.
            self.hold(request.start.conversation, self.sent, drop_in=True)
        return None

    def _takes(self, request: DeviceRequest) -> bool:
        """Whether the session carries ``request`` to its device."""
        hello = self.hello
        if hello is None:
            return False
        if request.type == CONVERSATION_START:
            # A Drop In, in a session with conversations, which the cloud's hello offers in
            # one of 3.15 or later: the hellos that began it said whether it has them, as
            # those that resume it say again (The session, hello).
            return (
                self.minor >= link.DROP_IN_MINOR
                and hello.drop_in is not None
                and self.has_conversations
            )
        if request.answer == "drop_in":
            # A session keeps the minor that it began with, which a hello of 3.15 that resumes
            # one of 3.14 does not raise, though that hello carries drop_in.
            return self.minor >= link.DROP_IN_MINOR and hello.drop_in is not None
        if request.answer == "setup":
            # Likewise, a hello of 3.16 that resumes a session of 3.15 does not raise it.
            return self.minor >= link.SETUP_MINOR and hello.setup is not None
        return self.minor >= link.CHANNELS_MINOR and hello.update is not None

    async def _first(self) -> Message | str:
        """The device's first message, which should be its hello; how the session ended if
        none came that the cloud can answer."""
        receiving = asyncio.create_task(self._channel.receive())
        ending = asyncio.create_task(self._ended.wait())
        try:
            done, _ = await asyncio.wait(
                {receiving, ending},
                timeout=self._settings.hello_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (receiving, ending):
                task.cancel()
            await asyncio.gather(receiving, ending, return_exceptions=True)
        if ending in done:
            if self.ending == RECONNECT:
                await self._close(Close.RESTART)
                return RECONNECT
            return await self._refuse(Bye(self.ending))
        if receiving not in done:
            return await self._refuse(Bye.NO_HELLO, link.NOT_IN_TIME)
        frame = receiving.result()
        if isinstance(frame, Closed):
            return _closed(frame)
        await self._budget.take(frame)
        first = link.read_message(frame)
        if isinstance(first, Unanswerable):
            return await self._refuse(Bye.INVALID_MESSAGE, first.why)
        return first

    async def _refuse(self, reason: Bye, message: str | None = None) -> str:
        """End the session before it is carried: a bye, then close."""
        await self._close(Close.NORMAL, link.bye(reason, message))
        return str(reason)

    async def _carry(self, heard: float) -> str:
        """Carry the session until one side ends it, or its connection is lost or falls
        silent, its silence timed from ``heard``, when the device's hello was read; how it
        ended. The session is given up before the close: one taken over closes with 4000 only
        once its newer connection has it, and with ``bye`` ``replaced`` otherwise, for that
        one then gets a new session."""
        writing = asyncio.create_task(self._write())
        handling = asyncio.create_task(self._handle_all())
        reading = asyncio.create_task(self._read(heard))
        ending = asyncio.create_task(self._ended.wait())
        tasks = {writing, handling, reading, ending}
        close: Close | None = Close.NORMAL
        try:
            await asyncio.wait({reading, ending}, return_when=asyncio.FIRST_COMPLETED)
            # The message in hand, giving the session up and the close, all within it.
            deadline = self.closing_by()
            reading.cancel()
            bye: Bye | None = None
            if self.ending is not None:
                ended = self.ending
                if ended not in (RECONNECT, STALLED, TAKEN_OVER):
                    bye = Bye(ended)
            elif (failure := reading.exception()) is not None:
                log.error(
                    "a device's session failed",
                    exc_info=failure,
                    extra={"device": str(self.device_id), **self.about()},
                )
                ended, bye, close = str(Bye.ERROR), Bye.ERROR, Close.INTERNAL
            else:
                ended = reading.result()
            if ended in PAUSES:
                await self._halt(handling)
                if self.ending is not None and self.ending not in PAUSES:
                    # The leave in hand, or a check, ended it for good meanwhile.
                    ended, bye = self.ending, Bye(self.ending)
            else:
                handling.cancel()
            if await self._settle(ended) is not Handing.HANDED and ended == TAKEN_OVER:
                ended, bye = str(Bye.REPLACED), Bye.REPLACED
            if ended == RECONNECT:
                close = Close.RESTART
                self._outbox.put_nowait(link.encode({"type": "reconnect"}))
            elif ended in (STALLED, SILENT):
                # Given up, the connection is closed without a close frame and without waiting
                # (Staying connected): what waits would not leave, or the device seems gone, so
                # neither would reach it (RFC 6455 §7.1.7). The server drops the connection as
                # the session returns, as ws's terminate() does; what was not sent is kept for
                # the session's next connection.
                close = None
                return ended
            elif ended == TAKEN_OVER:
                # The newer connection sends again what this one did not.
                close = Close.TAKEN_OVER
                while not self._outbox.empty():
                    self._outbox.get_nowait()
            elif bye is not None:
                self._outbox.put_nowait(link.encode(link.bye(bye, self._farewell)))
            self._outbox.put_nowait(close)
            # What was sent before leaves first, then the close.
            await asyncio.wait(
                {writing}, timeout=max(0, deadline - asyncio.get_running_loop().time())
            )
            return ended
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # Closed already, unless what waited did not leave: a device that reads nothing
            # would hold this close too.
            if close is not None:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout_at(self.closing_by()):
                        await self._channel.close(close)

    # The three tasks.

    async def _write(self) -> None:
        patience = link.STALLED_PINGS * self._settings.ping_interval
        while True:
            item = await self._outbox.get()
            if isinstance(item, Close):
                await self._channel.close(item)
                return
            try:
                async with asyncio.timeout(patience):
                    await self._channel.send(item)
            except TimeoutError:
                self.end(STALLED)
                return

    async def _read(self, heard: float) -> str:
        silence = link.SILENT_PINGS * self._settings.ping_interval
        # The clock starts when the device's hello is read, ``heard``, whatever the cloud does
        # before its own, such as a takeover's hand-over, and the device's first message after
        # the hellos may come hello_timeout later, since it pings only once it reads the
        # cloud's hello, which may take that long to reach it (Staying connected, since 3.11).
        # That hello_timeout holds the cloud's own delay: a device whose hello_timeout is not
        # above the cloud's gives up on a later hello, and so still sees a loss first.
        by = heard + self._settings.hello_timeout + silence
        while True:
            try:
                async with asyncio.timeout_at(by):
                    frame = await self._channel.receive()
            except TimeoutError:
                return SILENT
            if isinstance(frame, Closed):
                return _closed(frame)
            await self._budget.take(frame)
            ended = self._take(frame)
            if ended is not None:
                return ended
            by = asyncio.get_running_loop().time() + silence

    async def _handle_all(self) -> None:
        # What waits once the session ends is not handled: after a leave, for one, or once it
        # pauses.
        while self.ending is None and not self._halted:
            seq, message = await self._inbox.get()
            if self.ending is not None or self._halted:
                return
            if self._inbox.empty():
                self._dropping = False
            self._busy = True
            try:
                await self._handle(seq, message)
            except Exception:
                log.exception("a device's message could not be handled", extra=self.about())
                self._error(seq, Code.INTERNAL, "the cloud failed to handle the message")
            finally:
                self._busy = False
            self._queued.popleft()
            self._quiet()

    async def _halt(self, handling: asyncio.Task[None]) -> None:
        """Stop handling as the session pauses, once the message in hand, if any, is handled,
        within the end's ``close_timeout``: one stopped in its middle tears the session, which
        nothing then resumes."""
        self._halted = True
        if not self._busy:
            handling.cancel()
        left = self.closing_by() - asyncio.get_running_loop().time()
        await asyncio.wait({handling}, timeout=max(0, left))
        if not handling.done():
            handling.cancel()
            self._torn = True

    # Reading.

    def _take(self, frame: str | bytes) -> str | None:
        """Take one frame from the device; how the session ends, if it does."""
        message = link.read_message(frame)
        if isinstance(message, Unanswerable):
            return self._unanswerable(message)
        if message.seq is None:
            return self._unnumbered(message)
        match link.number(self.taken, message.seq):
            case Number.DUPLICATE:
                return None
            case Number.SKIPPED:
                self.end(Bye.OUT_OF_SEQUENCE)
                return str(Bye.OUT_OF_SEQUENCE)
        self.taken = message.seq
        try:
            self._inbox.put_nowait((message.seq, message.body))
        except asyncio.QueueFull:
            self._drop(message.seq)
        else:
            self._queued.append(message.seq)
        return None

    def _unnumbered(self, message: Message) -> str | None:
        kind = message.type
        if kind == "bye":
            return DEVICE_BYE
        if (problem := self._links.schema.problem(message.body)) is not None:
            # A hello, a ping, a pong or a reconnect that fails has no number for an error to
            # answer (Messages, Validation).
            return self._unanswerable(Unanswerable(f"{kind}: {problem}"))
        if kind != "ping":
            # The hello came already, and the others are the cloud's to send.
            self._note(kind, f"a device sent {kind} messages in its session: they are ignored")
            return None
        # What the device received, it needs no more.
        while self._kept and self.sent - len(self._kept) < message.body["received"]:
            self._kept.popleft()
        self._outbox.put_nowait(link.encode({"type": "pong", "received": self.received}))
        if self._pinged is None:
            # Its first ping on this connection follows what it sends again and the
            # device.changed that corrects its hello (Resuming a session: Its first ping).
            self._pinged = self.taken
            self._quiet()
        return None

    def _quiet(self) -> None:
        """End the session, if older than both sides, at its first quiet moment from the
        device's first ping on this connection, with ``bye`` ``newer_version``, for a session
        of the newer version: all that came before that ping handled, no message in hand, no
        conversation open, and no request whose asker still waits for its answer (The session,
        hello: A session older than both sides; ai-platform's ADR-0035, decision 3). What
        comes after the ping and crosses the bye is not handled, as with any bye."""
        if not self._older or not self._sending or self._pinged is None:
            return
        if self.received < self._pinged or self._busy or self.conversation is not None:
            return
        if not self._asked:
            self.end(Bye.NEWER_VERSION)

    def _stopped_waiting(self, seq: int) -> None:
        """Forget the request ``seq`` once its asker stops waiting: it needs no answer, which
        the session then takes as any that comes late (_answered)."""
        self._asked.pop(seq, None)
        self._quiet()

    def _unanswerable(self, frame: Unanswerable) -> str:
        """End the session over a frame that it cannot answer (Messages, Validation)."""
        self.end(Bye.INVALID_MESSAGE, frame.why)
        return str(Bye.INVALID_MESSAGE)

    def _drop(self, seq: int) -> None:
        """Drop the message ``seq``: as many as the backlog holds wait their turn. The device
        hears of it once until the backlog empties again."""
        if self._dropping:
            return
        self._dropping = True
        log.warning("a device sends more than the cloud takes: some messages are dropped")
        self._error(seq, Code.RATE_LIMITED, "too many messages; some were dropped")

    # Handling.

    async def _handle(self, seq: int, message: dict[str, Any]) -> None:
        problem = self._links.schema.problem(message)
        if problem is not None:
            self._error(seq, Code.INVALID_MESSAGE, problem)
            return
        kind = message["type"]
        if kind == "device.changed" and self.hello is not None:
            reported = self._reported(message)
            self.hello = self.hello.changed(message, reported)
            kept = reported == Reported() or await self._report(seq, reported)
            # One that answers a request carries the field that the request changes whole:
            # update, drop_in, or setup.
            if (asked := self._answered(message)) is not None:
                answer = asked.request.answer
                carried = answer is not None and getattr(reported, answer) is not None
                reply = Reply.CHANGED if kept and carried else Reply.FAILED
                self._links.answer(asked, Replied(reply, sent=True))
        elif kind == "error":
            if self._starting is not None and message.get("reply_to") == self._starting:
                # The device refused the conversation that the session started: none is held.
                self.conversation = self._starting = None
            if (asked := self._answered(message)) is not None:
                reply = refused(asked.request.type, message["code"])
                self._links.answer(asked, Replied(reply, sent=True))
            else:
                # An answer that comes late, or to what the cloud sent before, such as a
                # conversation's end: the first code is logged, as the first type is.
                self._note("error", "a device answered with an error", code=message["code"])
        elif kind == "conversation.end" and UUID(message["conversation"]) == self.conversation:
            # The device ended the conversation that the session holds.
            self.conversation = self._starting = None
            await self._links.conversation_ended(
                self, UUID(message["conversation"]), message["reason"]
            )
        elif kind == "conversation.request":
            await self._request(seq, message)
        elif kind == "leave" and self.minor >= link.LEAVE_MINOR:
            await self._leave(seq)
        elif kind == "mcp":
            await self._take_mcp(message)
        else:
            # Events come with the modules that take them; a conversation that the session
            # does not hold ended as its end crossed, or the cloud never held it, as one whose
            # request it refused; and a type the cloud does not know comes from a newer minor
            # version (Messages, Unknown content), as leave does in a session of 3.1. The first
            # type is logged: the device chooses how many come.
            self._note(
                "type", "a device sent messages of a type the cloud does not take", type=kind
            )

    async def _request(self, seq: int, message: dict[str, Any]) -> None:
        """Open the conversation that the device's conversation.request ``seq`` asks for, and
        answer with its conversation.start, which the device cannot refuse, so that the
        session holds it once sent; or with an error: ``unavailable`` in a session without
        conversations, and whenever the cloud cannot open one now, as when its store cannot be
        reached (Conversations, Opening one). The device asks for one outside any: one that
        the session still holds, the device refuses, as the device's wins when both sides
        open one at once, or it left it, which the cloud then ends."""
        hello = self.hello
        if hello is None or not self.has_conversations:
            self._error(seq, Code.UNAVAILABLE, "the session holds no conversations")
            return
        context = message["context"]
        battery = context.get("battery")
        requested = Requested(
            conversation=UUID(message["conversation"]),
            device_id=self.device_id,
            home_id=self.home_id,
            registered=self.registered,
            trigger=message["trigger"],
            battery=None if battery is None else float(battery),
            charging=context.get("charging"),
            time_zone=hello.time_zone,
            languages=hello.languages,
        )
        left, self.conversation, self._starting = self.conversation, None, None
        try:
            if left is not None:
                await self._links.left(self, left)
            answer = await self._links.open_conversation(requested)
        except Exception:
            log.exception(
                "a conversation could not be opened",
                extra={"device": str(self.device_id), **self.about()},
            )
            answer = Refused(Code.UNAVAILABLE)
        if isinstance(answer, Opened) and self.revoked:
            # A check found the device gone from its home as the conversation opened: its
            # session holds none, and its bye comes.
            answer = Refused(Code.UNAVAILABLE)
            await self._links.forsake(self, requested.conversation)
        match answer:
            case Opened(url=url, token=token):
                self.hold(requested.conversation, None, drop_in=False)
                self._send(link.conversation_start(seq, requested.conversation, url, token))
            case Refused(code=code, retry_after=retry_after):
                self._error(seq, code, "the cloud cannot open a conversation now", retry_after)

    def _reported(self, message: dict[str, Any]) -> Reported:
        """What a valid device.changed reports that the registry keeps, as the session reads
        it: ``update`` in a session of 3.8 or later, ``drop_in`` in one of 3.15 or later, and
        ``setup`` in one of 3.16 or later, since the schemas of before ask a device.changed for
        other fields (device.changed)."""
        update = drop_in = setup = None
        if "update" in message and self.minor >= link.UPDATE_MINOR:
            update = link.read_update(message["update"], self.minor)
        if "drop_in" in message and self.minor >= link.DROP_IN_MINOR:
            drop_in = message["drop_in"]["on"]
        if "setup" in message and self.minor >= link.SETUP_MINOR:
            setup = message["setup"]["open"]
        allowed = message.get("allowed_classes")
        return Reported(update, drop_in, None if allowed is None else tuple(allowed), setup)

    async def _take_mcp(self, message: dict[str, Any]) -> None:
        """Take the device's MCP ``message``: the catalogue that the cloud waits for, or the
        news that it changed. Any other is a subscription's acknowledgement, or an answer that
        comes late."""
        payload = message["payload"]
        if capabilities.tells_change(payload):
            self._ask_catalogue()
        elif self._listing is not None and message.get("reply_to") == self._listing:
            seq = self._listing
            await self._take_catalogue(payload)
            self._listed(seq)

    async def _take_catalogue(self, payload: dict[str, Any]) -> None:
        """Keep the catalogue that the MCP message ``payload`` carries. What was kept stays when
        it carries none, or when it cannot be kept: the next session asks again."""
        catalogue = read_catalogue(
            payload, self._settings.capabilities, self._settings.capability_text
        )
        if catalogue is None:
            self._note("capabilities", "a device did not say what it offers")
            return
        if catalogue.left_out:
            self._note(
                "left out",
                "the cloud leaves out some of what a device offers",
                left_out=str(catalogue.left_out),
            )
        try:
            await self._links.keep_capabilities(self, catalogue)
        except Exception:
            log.exception(
                "what a device offers could not be kept",
                extra={"device": str(self.device_id), **self.about()},
            )

    async def _report(self, seq: int, reported: Reported) -> bool:
        """Keep what the device's device.changed ``seq`` ``reported``; whether it was kept. A
        report that cannot be kept is answered with ``error`` ``internal``, and the session
        goes on: the device's next report, or its next hello, brings it again."""
        try:
            await self._links.report(self, reported)
        except Exception:
            log.exception(
                "a device's report could not be kept",
                extra={"device": str(self.device_id), **self.about()},
            )
            self._error(seq, Code.INTERNAL, "the report could not be kept")
            return False
        return True

    def _answered(self, message: dict[str, Any]) -> Relayed | None:
        """The request that ``message`` answers, while its asker waits: once."""
        return self._asked.pop(message.get("reply_to"), None)

    async def _leave(self, seq: int) -> None:
        """Remove the device from its home, as its leave ``seq`` asks, then end the session
        with ``bye`` ``left``; with ``bye`` ``revoked`` if a removal in the app came first. A
        removal that fails is answered with ``error`` ``internal``, and the session goes on:
        the device may ask again (leave). The device ended its conversation first: one that the
        session still holds, the cloud ends before the bye, a Drop In ``not_allowed`` and
        another ``error`` (leave: "It ends any conversation the device still has")."""
        self.leaving = True
        try:
            left = await self._links.remove(self)
        except Exception:
            self.leaving = False
            log.exception(
                "a device could not leave its home",
                extra={"device": str(self.device_id), **self.about()},
            )
            self._error(seq, Code.INTERNAL, "the device could not be removed")
            return
        await self._links.settle_removed(self)
        self.end(Bye.LEFT if left else Bye.REVOKED)

    # Sending.

    def _send(self, message: dict[str, Any]) -> None:
        """Number ``message``, and send it after what was sent before, keeping it until the
        device says it received it."""
        self.sent += 1
        text = link.numbered(message, self.sent)
        self._kept.append(text)
        self._outbox.put_nowait(text)

    def _error(
        self, reply_to: int, code: Code, text: str, retry_after: float | None = None
    ) -> None:
        self._send(link.error(reply_to, code, text, retry_after))

    def _note(self, key: str, text: str, **about: str) -> None:
        """Log ``text``, with ``about``, once in the session for each ``key``. The keys are
        the cloud's own, or the unnumbered types: what one session logs and keeps of them is
        bounded, whatever its device sends."""
        if key not in self._noted:
            self._noted.add(key)
            log.info(text, extra={"device": str(self.device_id), **self.about(), **about})


def _closed(closed: Closed) -> str:
    """How a session ended whose connection closed: a message too large, text that is no UTF-8,
    frames past the link's rules and a frame past WebSocket's own end it as ``invalid_message``
    would, whichever side closed, for their sender would send them again on a resumed one
    (Messages: Sizes, Validation since 3.5 and 3.6, and Frames). Any other close leaves the
    session to resume (Resuming a session)."""
    match closed.code:
        case Close.PROTOCOL_ERROR:
            return INVALID_FRAME
        case Close.TOO_BIG:
            return TOO_BIG
        case Close.POLICY:
            return FLOODED
        case Close.INVALID_TEXT:
            return INVALID_TEXT
    return CLOSED


class Budget:
    """What a replica takes from one device: ``rate`` messages a second, in bursts of up to
    ``burst``, and ``text_rate`` characters of their text a second, in bursts of up to
    ``text_burst``."""

    def __init__(self, settings: LinkSettings) -> None:
        self._messages = TokenBucket(settings.rate, settings.burst)
        self._text = TokenBucket(settings.text_rate, settings.text_burst)

    async def take(self, frame: str | bytes) -> None:
        """Wait until ``frame`` may be read, then count it."""
        await self._messages.take()
        await self._text.take(len(frame))

    def full(self) -> bool:
        """Whether nothing taken from it is left to make up."""
        return self._messages.full() and self._text.full()

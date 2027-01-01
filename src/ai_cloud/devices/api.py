# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of the devices.

The api process serves ``Devices.router``: the app API's devices, and the devices' token
endpoint and control channel. It runs ``Devices.run`` beside, which checks the control
channels it holds, and calls ``Devices.going_away`` before it stops. The worker runs
``consumers``, by which a deleted home's devices are revoked, and ``sweeps``, which remove what
is past its time; ``ai-cloud migrate`` runs ``MIGRATIONS``.

The drop-ins module opens Drop Ins through ``Devices.target`` and ``Devices.start``, and the
conversation module the conversations that the devices ask for, which a session opens through
``Conversations.open``. Both keep theirs, and the entry points give the devices one
``Conversations`` for both, which the sessions ask what they hold and tell how the devices
ended it; the conversation module checks through ``Registrations`` that a device is still in
its home once it stored its conversation. In the worker, the modules reach the devices through
``Registry``. The devices' ``OUTBOX`` carries ``DeviceRemoved``, by which the other modules
forget what they keep of a device that left its home.
"""

import asyncio
import uuid
from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import AccountDeleted, Accounts, HomeDeleted, MemberRemoved
from ai_cloud.devices.adapters.accounts import AccountsPeople
from ai_cloud.devices.adapters.postgres import PostgresStore
from ai_cloud.devices.adapters.redis import (
    RedisAssertions,
    RedisHints,
    RedisPresence,
    RedisRelay,
    RedisSessions,
)
from ai_cloud.devices.db.tables import MIGRATIONS, OUTBOX
from ai_cloud.devices.domain.capabilities import Capability
from ai_cloud.devices.domain.conversations import Opened, Refused, Requested, device_identity
from ai_cloud.devices.domain.errors import DeviceTimedOut
from ai_cloud.devices.domain.events import DeviceRemoved
from ai_cloud.devices.domain.link import MAJOR, MAX_MESSAGE, MINOR, Code, EndReason
from ai_cloud.devices.domain.model import Held, Target
from ai_cloud.devices.domain.requests import ConversationStart, Replied, Reply
from ai_cloud.devices.ports import Conversations, DropInSwitch, Lowests, Releases
from ai_cloud.devices.routes import router
from ai_cloud.devices.service import DevicesService, DeviceTokens, Forgetting, Links, Sweeps
from ai_cloud.devices.settings import DevicesSettings
from ai_cloud.shared.app_api import AppApiSettings
from ai_cloud.shared.events import Consumer
from ai_cloud.shared.jose import SigningKeys, TokenSettings
from ai_cloud.shared.rates import RedisRateLimiter
from ai_cloud.shared.sweeps import Sweep

__all__ = [
    "LINK_VERSION",
    "MAX_MESSAGE",
    "MIGRATIONS",
    "OUTBOX",
    "Capabilities",
    "Capability",
    "Code",
    "ConversationStart",
    "Conversations",
    "DeviceRemoved",
    "DeviceTimedOut",
    "Devices",
    "DevicesSettings",
    "EndReason",
    "Held",
    "Opened",
    "Refused",
    "Registrations",
    "Registry",
    "Replied",
    "Reply",
    "Requested",
    "Target",
    "consumers",
    "device_identity",
    "sweeps",
]

# The version of the cloud link that the devices speak: its major, and its newest minor.
LINK_VERSION = (MAJOR, MINOR)

CHALLENGE_RATE_PREFIX = "devices:challenge-rate:"
TOKEN_RATE_PREFIX = "devices:token-rate:"
CONNECTION_RATE_PREFIX = "devices:connection-rate:"
RELAY_RATE_PREFIX = "devices:relay-rate:"
DEVICE_RELAY_RATE_PREFIX = "devices:device-relay-rate:"


class Devices:
    """The devices module, put together for the api process."""

    def __init__(
        self,
        settings: DevicesSettings,
        app_api: AppApiSettings,
        tokens: TokenSettings,
        *,
        keys: SigningKeys,
        accounts: Accounts,
        engine: AsyncEngine,
        redis: Redis,
        lowests: Lowests,
        releases: Releases,
        drop_ins: DropInSwitch,
        conversations: Conversations,
    ) -> None:
        """``lowests`` are the lowest versions that the cloud allows, and ``releases`` those
        that the channels offer, which the updates module keeps; ``drop_ins`` is the service's
        switch of Drop In, and ``conversations`` the conversations that the cloud holds with
        the devices, which the conversation and drop-ins modules keep."""
        store = PostgresStore(engine)
        presence = RedisPresence(redis, settings.link.presence_ttl)
        sessions = sessions_in(redis, settings)
        hints = RedisHints(redis)
        device_tokens = DeviceTokens(
            settings=settings,
            tokens=tokens,
            keys=keys,
            store=store,
            assertions=RedisAssertions(redis),
            token_rate=RedisRateLimiter(redis, (TOKEN_RATE_PREFIX, settings.token_rate)),
        )
        self._links = Links(
            settings=settings.link,
            leeway=tokens.leeway,
            tokens=device_tokens,
            store=store,
            presence=presence,
            sessions=sessions,
            hints=hints,
            connection_rate=RedisRateLimiter(
                redis, (CONNECTION_RATE_PREFIX, settings.connection_rate)
            ),
            lowests=lowests,
            releases=releases,
            # This replica hears the answers to its update requests at an address of its own.
            relay=RedisRelay(redis, uuid.uuid7()),
            answer_timeout=settings.device_answer_timeout,
            conversations=conversations,
        )
        self._service = service = DevicesService(
            settings=settings,
            app_api=app_api,
            store=store,
            people=AccountsPeople(accounts),
            presence=presence,
            sessions=sessions,
            hints=hints,
            challenge_rate=RedisRateLimiter(
                redis, (CHALLENGE_RATE_PREFIX, settings.challenge_rate)
            ),
            relay_rate=RedisRateLimiter(
                redis,
                (RELAY_RATE_PREFIX, settings.relay_rate),
                (DEVICE_RELAY_RATE_PREFIX, settings.device_relay_rate),
            ),
            lowests=lowests,
            releases=releases,
            requests=self._links,
            drop_ins=drop_ins,
        )
        self.router = router(service, device_tokens, self._links)

    async def target(self, home_id: UUID, device_id: UUID) -> Target | None:
        """What the cloud knows of one of the home's devices for a Drop In on it; None if the
        home holds no such device."""
        return await self._service.target(home_id, device_id)

    async def count_relay(self, account_id: UUID, device_id: UUID) -> float:
        """0 if the rates of the requests relayed to the devices take one more from the account
        to the device, which counts against both; otherwise the seconds until both would, and
        nothing counts. ``RatesUnavailable`` if they cannot be counted now."""
        return await self._service.count_relay(account_id, device_id)

    async def give_back_relay(self, account_id: UUID, device_id: UUID) -> None:
        """Give back what ``count_relay`` counted, for a request that the device was not asked
        after all; while the rates cannot count, it stays counted."""
        await self._service.give_back_relay(account_id, device_id)

    async def start(
        self, device_id: UUID, connection: UUID, start: ConversationStart, *, by: float
    ) -> Replied:
        """Send a Drop In's conversation.start in the session that ``connection`` holds, on
        whichever replica holds it; why the session could not take it, unsent, or the
        device's refusal. ``DeviceTimedOut`` if none came by the loop's time ``by``: a device
        that joins the room answers nothing."""
        return await self._service.start(device_id, connection, start, by=by)

    async def run(self, stop: asyncio.Event) -> None:
        """Check the control channels that this process holds, until ``stop`` is set."""
        await self._links.run(stop)

    async def going_away(self) -> None:
        """Before the process stops: ask each device connected to it to connect again."""
        await self._links.going_away()


class Registry:
    """The devices, as the worker reaches them for the other modules."""

    def __init__(self, engine: AsyncEngine, redis: Redis) -> None:
        self._store = PostgresStore(engine)
        self._hints = RedisHints(redis)

    async def registered(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        """Those of ``device_ids`` that their homes still hold, and when each was registered:
        its registration, as ``Requested`` has it."""
        async with self._store.transaction() as store:
            return await store.registrations(device_ids)

    async def check(self, device_ids: Collection[UUID]) -> None:
        """Have the sessions of ``device_ids`` checked, wherever a replica holds them; raises
        if the hint could not be sent. One lost on its way, their replica's next check finds
        what it would have said."""
        await self._hints.publish(device_ids)


class Capabilities:
    """What the devices offer, for what acts on them: a conversation's agent, whose process
    holds no device's control channel."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._store = PostgresStore(engine)

    async def offered(self, device_id: UUID) -> tuple[Capability, ...]:
        """What ``device_id`` offers, as it last said, connected or not: none until it said, and
        none for a device that no home holds."""
        async with self._store.transaction() as store:
            return await store.capabilities(device_id)


class Registrations:
    """The devices' registrations, as the other modules check them."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._store = PostgresStore(engine)

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        """Whether the home of ``device_id`` still holds it under the registration
        ``registered``: not once it left, nor once it was registered again."""
        async with self._store.transaction() as store:
            found = await store.registrations([device_id])
        return found.get(device_id) == registered


def sessions_in(redis: Redis, settings: DevicesSettings) -> RedisSessions:
    """The devices' sessions, in ``redis``."""
    return RedisSessions(redis, settings.link.presence_ttl, settings.link.resume_window)


def consumers(settings: DevicesSettings, engine: AsyncEngine, redis: Redis) -> list[Consumer]:
    """What the devices do with the other modules' events, in the worker: a deleted home's
    devices are revoked, and what a person asked for goes with their place in a home, or with
    their account."""
    forgetting = Forgetting(PostgresStore(engine), RedisHints(redis), sessions_in(redis, settings))
    return [
        Consumer("devices.home_deletions", {HomeDeleted.TYPE: forgetting.home_deleted}),
        Consumer("devices.member_removals", {MemberRemoved.TYPE: forgetting.member_removed}),
        Consumer("devices.account_deletions", {AccountDeleted.TYPE: forgetting.account_deleted}),
    ]


def sweeps(settings: DevicesSettings, app_api: AppApiSettings, engine: AsyncEngine) -> list[Sweep]:
    """What the worker sweeps of the devices' data: the challenges past their time, and the
    first answers that no retry gets any more."""
    sweeping = Sweeps(PostgresStore(engine), app_api)
    every = settings.sweeps
    return [
        Sweep("devices.expired_challenges", every.expired_challenges, sweeping.expired_challenges),
        Sweep("devices.first_answers", every.first_answers, sweeping.first_answers),
    ]

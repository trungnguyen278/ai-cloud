# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of the devices.

The api process serves ``Devices.router``: the app API's devices, and the devices' token
endpoint and control channel. It runs ``Devices.run`` beside, which checks the control
channels it holds, and calls ``Devices.going_away`` before it stops. The worker runs
``consumers``, by which a deleted home's devices are revoked, and ``sweeps``, which remove what
is past its time; ``ai-cloud migrate`` runs ``MIGRATIONS``.
"""

import asyncio
import uuid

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
from ai_cloud.devices.db.tables import MIGRATIONS
from ai_cloud.devices.domain.link import MAJOR, MAX_MESSAGE, MINOR
from ai_cloud.devices.ports import DropInSwitch, Lowests, Releases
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
    "Devices",
    "DevicesSettings",
    "consumers",
    "sweeps",
]

# The version of the cloud link that the devices speak: its major, and its newest minor.
LINK_VERSION = (MAJOR, MINOR)

CHALLENGE_RATE_PREFIX = "devices:challenge-rate:"
TOKEN_RATE_PREFIX = "devices:token-rate:"
CONNECTION_RATE_PREFIX = "devices:connection-rate:"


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
    ) -> None:
        """``lowests`` are the lowest versions that the cloud allows, and ``releases`` those
        that the channels offer, which the updates module keeps; ``drop_ins`` is the service's
        switch of Drop In, which the drop-ins module keeps."""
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
            token_rate=RedisRateLimiter(redis, TOKEN_RATE_PREFIX, settings.token_rate),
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
                redis, CONNECTION_RATE_PREFIX, settings.connection_rate
            ),
            lowests=lowests,
            releases=releases,
            # This replica hears the answers to its update requests at an address of its own.
            relay=RedisRelay(redis, uuid.uuid7()),
            answer_timeout=settings.device_answer_timeout,
        )
        service = DevicesService(
            settings=settings,
            app_api=app_api,
            store=store,
            people=AccountsPeople(accounts),
            presence=presence,
            sessions=sessions,
            hints=hints,
            challenge_rate=RedisRateLimiter(redis, CHALLENGE_RATE_PREFIX, settings.challenge_rate),
            lowests=lowests,
            releases=releases,
            requests=self._links,
            drop_ins=drop_ins,
        )
        self.router = router(service, device_tokens, self._links)

    async def run(self, stop: asyncio.Event) -> None:
        """Check the control channels that this process holds, until ``stop`` is set."""
        await self._links.run(stop)

    async def going_away(self) -> None:
        """Before the process stops: ask each device connected to it to connect again."""
        await self._links.going_away()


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

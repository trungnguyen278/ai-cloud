# SPDX-License-Identifier: MIT
"""The ``worker`` process: background work (docs/decisions/0001-architecture.md, decision 3).

It relays every module's events from its outbox to its stream, and hands them to each
module's consumers (docs/decisions/0009-domain-events.md). Several workers may run at once:
each event reaches its stream once, and each consumer once at least. It runs every module's
sweeps, which remove what is past its time (docs/decisions/0016-sweeps.md): each worker runs
each of them, and they share the rows.

While it runs, it renews its heartbeat, which its container's check reads
(``entry/health.py``).

It stops on SIGINT or SIGTERM, and on Ctrl+Break on Windows, which has no SIGTERM to send:
the relay finishes its round, each consumer the event it handles, within its
``handler_timeout``, and each sweep its batch.
"""

import asyncio
import logging
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Self

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import OUTBOX as ACCOUNTS
from ai_cloud.accounts.api import sweeps as accounts_sweeps
from ai_cloud.conversation.api import OUTBOX as CONVERSATION
from ai_cloud.conversation.api import consumers as conversation_consumers
from ai_cloud.conversation.api import sweeps as conversation_sweeps
from ai_cloud.devices.api import OUTBOX as DEVICES
from ai_cloud.devices.api import consumers as devices_consumers
from ai_cloud.devices.api import sweeps as devices_sweeps
from ai_cloud.drop_ins.api import OUTBOX as DROP_INS
from ai_cloud.drop_ins.api import consumers as drop_ins_consumers
from ai_cloud.drop_ins.api import sweeps as drop_ins_sweeps
from ai_cloud.entry.health import Heartbeat, heartbeat_path
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.database import DATABASE_URL_ENV, create_engine, database_url
from ai_cloud.shared.events import Consumer, Outbox
from ai_cloud.shared.events.consumers import Subscription
from ai_cloud.shared.events.relay import Relay
from ai_cloud.shared.events.streams import RedisEventQueue
from ai_cloud.shared.livekit import LiveKit, LiveKitKeys, livekit_client
from ai_cloud.shared.redis import REDIS_URL_ENV, create_redis, redis_url
from ai_cloud.shared.secrets import read_secret
from ai_cloud.shared.sweeps import Sweep, Sweeper

APPLICATION_NAME = "ai-cloud worker"  # how its connections appear in PostgreSQL

# Every module's outbox.
OUTBOXES: tuple[Outbox, ...] = (ACCOUNTS, DEVICES, DROP_INS, CONVERSATION)

type Consumers = Callable[[CloudSettings, AsyncEngine, Redis, LiveKit | None], Sequence[Consumer]]
type Sweeps = Callable[[CloudSettings, AsyncEngine, Redis, LiveKit | None], Sequence[Sweep]]


def module_consumers(
    settings: CloudSettings, engine: AsyncEngine, redis: Redis, livekit: LiveKit | None
) -> list[Consumer]:
    """Every module's consumers, with its settings, on the worker's database, Redis and
    LiveKit, None when the configuration names no server."""
    return [
        *devices_consumers(settings.devices, engine, redis),
        *drop_ins_consumers(engine, redis, livekit),
        *conversation_consumers(engine, redis, livekit),
    ]


def module_sweeps(
    settings: CloudSettings, engine: AsyncEngine, redis: Redis, livekit: LiveKit | None
) -> list[Sweep]:
    """Every module's sweeps, with its settings, on the worker's database, Redis and
    LiveKit, None when the configuration names no server."""
    return [
        *accounts_sweeps(settings.accounts, settings.app_api, engine),
        *devices_sweeps(settings.devices, settings.app_api, engine),
        *drop_ins_sweeps(settings.drop_ins, engine, redis, livekit),
        *conversation_sweeps(settings.conversation, engine, redis, livekit),
    ]


# What tells the process to stop. Windows sends no SIGTERM, but Ctrl+Break.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM) + (
    (signal.SIGBREAK,) if hasattr(signal, "SIGBREAK") else ()
)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerSecrets:
    """What the worker needs from the environment or the secret store."""

    database_url: str
    redis_url: str
    # None when the configuration names no LiveKit server.
    livekit: LiveKitKeys | None

    @classmethod
    def read(cls, settings: CloudSettings, environ: Mapping[str, str] | None = None) -> Self:
        """The secrets that ``settings`` need, checked; ``ConfigError`` names what is missing
        or malformed."""
        database = read_secret(DATABASE_URL_ENV, environ)
        database_url(database)
        return cls(
            database_url=database,
            redis_url=redis_url(read_secret(REDIS_URL_ENV, environ)),
            livekit=LiveKitKeys.read(settings.livekit, environ),
        )


async def serve(
    settings: CloudSettings,
    secrets: WorkerSecrets,
    stop: asyncio.Event,
    *,
    outboxes: Sequence[Outbox] = OUTBOXES,
    consumers: Consumers = module_consumers,
    sweeps: Sweeps = module_sweeps,
    heartbeat: Path | None = None,
) -> None:
    """Relay the outboxes' events, and run the consumers that ``consumers`` makes and the
    sweeps that ``sweeps`` makes, until ``stop`` is set, renewing the heartbeat at
    ``heartbeat``, or in the temporary directory, meanwhile. ``OSError`` when the heartbeat
    cannot be written as the worker starts."""
    beats = Heartbeat(heartbeat or heartbeat_path(), settings.worker.heartbeat_timeout)
    engine = create_engine(secrets.database_url, settings.database, APPLICATION_NAME)
    redis = create_redis(secrets.redis_url, settings.redis)
    livekit = livekit_client(settings.livekit, secrets.livekit)
    queue = RedisEventQueue(redis)
    try:
        beats.beat()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(beats.run(stop))
            tasks.create_task(Relay(engine, queue, outboxes, settings.events).run(stop))
            for consumer in consumers(settings, engine, redis, livekit):
                tasks.create_task(Subscription(consumer, queue, settings.events).run(stop))
            for sweep in sweeps(settings, engine, redis, livekit):
                tasks.create_task(Sweeper(sweep, settings.sweeps).run(stop))
    finally:
        if livekit is not None:
            await livekit.aclose()
        await redis.aclose()
        await engine.dispose()


def run(settings: CloudSettings, secrets: WorkerSecrets) -> None:
    """Work until the process is told to stop."""
    asyncio.run(_until_stopped(settings, secrets))
    log.info("the worker process has stopped")


async def _until_stopped(settings: CloudSettings, secrets: WorkerSecrets) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def stopping(signum: int, _frame: FrameType | None) -> None:
        if not stop.is_set():
            log.info("the worker process stops", extra={"signal": signal.Signals(signum).name})
        loop.call_soon_threadsafe(stop.set)

    before = {each: signal.signal(each, stopping) for each in STOP_SIGNALS}
    try:
        await serve(settings, secrets, stop)
    finally:
        for each, handler in before.items():
            signal.signal(each, handler)

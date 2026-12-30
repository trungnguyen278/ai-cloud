# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of the conversation module.

The api process gives ``ConversationModule`` to the devices, beside Drop In, behind their one
``Conversations`` port: their sessions open through it the conversations that the devices ask
for, ask what conversations they hold, and tell how the devices end them
(docs/decisions/0031-conversations.md). ``ai-cloud migrate`` runs ``MIGRATIONS``. The worker
runs ``consumers``, which close the room of each conversation that ends and forget the
conversations of a deleted home and of a removed device, and ``sweeps``. Each takes the
LiveKit server's rooms, or None when the deployment names no server: the cloud then opens no
conversation. The agent's check tells ``use_of_the_day``.
"""

from collections.abc import Collection
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.db.tables import MIGRATIONS, OUTBOX
from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.ports import Rooms
from ai_cloud.conversation.service import (
    Closings,
    Conversations,
    Forgetting,
    Sweeps,
    budget_of,
    todays_use,
)
from ai_cloud.conversation.settings import (
    GEMINI_API_KEY_ENV,
    NO_MODEL,
    ConversationSettings,
    model_key,
)
from ai_cloud.devices.api import (
    DeviceRemoved,
    Held,
    Opened,
    Refused,
    Registrations,
    Registry,
    Requested,
)
from ai_cloud.shared.events import Consumer
from ai_cloud.shared.sweeps import Sweep

__all__ = [
    "GEMINI_API_KEY_ENV",
    "MIGRATIONS",
    "NO_MODEL",
    "OUTBOX",
    "ConversationModule",
    "ConversationSettings",
    "consumers",
    "model_key",
    "sweeps",
    "use_of_the_day",
]


class ConversationModule:
    """The conversation module, put together for a process, with the rooms of its LiveKit
    server: None when the deployment names no server."""

    def __init__(
        self, settings: ConversationSettings, engine: AsyncEngine, *, rooms: Rooms | None
    ) -> None:
        self._conversations = Conversations(
            PostgresStore(engine),
            Registrations(engine),
            rooms,
            agent=settings.agent_name,
            budget=budget_of(settings),
            open_timeout=settings.open_timeout,
        )

    async def open(self, requested: Requested) -> Opened | Refused:
        return await self._conversations.open(requested)

    async def current(self, device_id: UUID) -> Held | None:
        return await self._conversations.current(device_id)

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        return await self._conversations.held(conversations)

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        await self._conversations.ended(device_id, conversation, reason)

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        await self._conversations.end(device_id, conversation, reason)


async def use_of_the_day(settings: ConversationSettings, engine: AsyncEngine) -> str:
    """What the models took of the day's budget so far, and what is left of it, in one line for
    who runs the cloud (docs/decisions/0034-metering-and-the-daily-budget.md, decision 6)."""
    return await todays_use(settings, PostgresStore(engine))


def consumers(
    settings: ConversationSettings, engine: AsyncEngine, redis: Redis, rooms: Rooms | None
) -> list[Consumer]:
    """What the conversation module does with events, in the worker: each conversation that
    ends has its device's session checked, and its room closed; a deleted home's
    conversations go, as PRIV-4 says, and a removed device's, as the cloud link's leave
    does."""
    closings = Closings(settings, rooms, Registry(engine, redis))
    forgetting = Forgetting(PostgresStore(engine))
    return [
        Consumer("conversation.session_checks", {ConversationEnded.TYPE: closings.check_session}),
        Consumer("conversation.room_closings", {ConversationEnded.TYPE: closings.close_room}),
        Consumer("conversation.home_deletions", {HomeDeleted.TYPE: forgetting.home_deleted}),
        Consumer("conversation.device_removals", {DeviceRemoved.TYPE: forgetting.device_removed}),
    ]


def sweeps(
    settings: ConversationSettings, engine: AsyncEngine, redis: Redis, rooms: Rooms | None
) -> list[Sweep]:
    """What the worker sweeps of the conversations: those that nothing holds any more, and
    those past ended_retention."""
    sweeping = Sweeps(settings, PostgresStore(engine), Registry(engine, redis), rooms)
    every = settings.sweeps
    return [
        Sweep("conversation.orphans", every.orphans, sweeping.orphans),
        Sweep("conversation.ended", every.ended, sweeping.ended),
    ]

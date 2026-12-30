# SPDX-License-Identifier: MIT
"""Conversations written straight to their store, for the tests of what no request makes: the
worker's sweeps and consumers, and the races that the store's locks settle; and the ends
that their outbox holds."""

import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app_api import Cloud

from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.domain.model import Conversation

# The registration of the devices of the conversations that the tests write, unless one says
# another.
REGISTERED = datetime(2026, 12, 27, 8, 0, tzinfo=UTC)


def zone_of_another_day() -> str:
    """A time zone whose day is not UTC's now, whatever the hour: what the budget's day is taken
    from shows in it. One is 14 hours ahead, and the other 11 behind."""
    return "Pacific/Kiritimati" if datetime.now(UTC).hour >= 10 else "Pacific/Pago_Pago"


async def added(
    store: PostgresStore,
    device_id: UUID | None = None,
    *,
    home_id: UUID | None = None,
    registered: datetime | None = None,
    create_time: datetime | None = None,
) -> Conversation:
    """A conversation on ``device_id``, a new device if none, in ``home_id``, a new home if
    none, under the registration ``registered``, REGISTERED if none, opened at
    ``create_time``, now if none."""
    conversation = Conversation(
        id=uuid.uuid7(),
        home_id=home_id or uuid.uuid7(),
        device_id=device_id or uuid.uuid7(),
        registered=registered or REGISTERED,
        trigger="wake_word",
        battery=82.0,
        charging=False,
        time_zone="Asia/Ho_Chi_Minh",
        languages=("vi", "en"),
        create_time=create_time or datetime.now(UTC),
    )
    async with store.transaction() as transaction:
        assert await transaction.add(conversation)
    return conversation


async def why(cloud: Cloud, conversation: Conversation | UUID | str) -> Any:
    """Why ``conversation`` ended, None while it lasts, and "gone" once the cloud forgot it."""
    if isinstance(conversation, Conversation):
        conversation = conversation.id
    found = await cloud.sql(
        "SELECT end_reason FROM conversation.conversations WHERE id = :id",
        id=UUID(str(conversation)),
    )
    return found[0].end_reason if found else "gone"


async def ends_written(cloud: Cloud) -> list[str]:
    """The conversations whose end the outbox holds, in the order written."""
    rows = await cloud.sql(
        "SELECT subject FROM conversation.outbox WHERE type = :type ORDER BY seq",
        type=ConversationEnded.TYPE,
    )
    return [row.subject for row in rows]

# SPDX-License-Identifier: MIT
"""Drop Ins written straight to their store, for the tests of what no request makes: the
worker's sweeps and consumers, and the races that the store's locks settle; and the ends
that their outbox holds."""

import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app_api import Cloud

from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.domain.events import DropInEnded
from ai_cloud.drop_ins.domain.model import Asked, DropIn


async def added(
    store: PostgresStore,
    device_id: UUID | None = None,
    *,
    home_id: UUID | None = None,
    drop_in_id: UUID | None = None,
    member_id: UUID | None = None,
    session_id: UUID | None = None,
    started: bool = True,
) -> DropIn:
    """A Drop In on ``device_id``, a new device if none, in ``home_id``, a new home if none,
    by ``member_id`` from ``session_id``, new ones if none, under way if ``started``, pending
    otherwise."""
    drop_in, asked = asking(
        device_id,
        home_id=home_id,
        drop_in_id=drop_in_id,
        member_id=member_id,
        session_id=session_id,
    )
    async with store.transaction() as transaction:
        assert await transaction.add(drop_in, asked)
        if started:
            assert await transaction.start(drop_in.id, drop_in.create_time)
    return drop_in


def asking(
    device_id: UUID | None = None,
    *,
    home_id: UUID | None = None,
    drop_in_id: UUID | None = None,
    member_id: UUID | None = None,
    session_id: UUID | None = None,
) -> tuple[DropIn, Asked]:
    """A Drop In that has yet to be added, as ``added`` names it, and the request for it."""
    drop_in = DropIn(
        id=drop_in_id or uuid.uuid7(),
        home_id=home_id or uuid.uuid7(),
        device_id=device_id or uuid.uuid7(),
        device_name="Bi",
        member_id=member_id or uuid.uuid7(),
        display_name="Linh",
        create_time=datetime.now(UTC),
        start_time=None,
        end_time=None,
        end_reason=None,
    )
    return drop_in, Asked(uuid.uuid7(), session_id or uuid.uuid7(), uuid.uuid7(), b"a request")


async def why(cloud: Cloud, drop_in: DropIn) -> Any:
    """Why ``drop_in`` ended, None while it lasts, and "gone" once the cloud forgot it."""
    found = await cloud.sql(
        "SELECT end_reason FROM drop_ins.drop_ins WHERE id = :id", id=drop_in.id
    )
    return found[0].end_reason if found else "gone"


async def ends_written(cloud: Cloud) -> list[str]:
    """The Drop Ins whose end the outbox holds, in the order written."""
    rows = await cloud.sql(
        "SELECT subject FROM drop_ins.outbox WHERE type = :type ORDER BY seq", type=DropInEnded.TYPE
    )
    return [row.subject for row in rows]

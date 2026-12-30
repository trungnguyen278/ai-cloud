# SPDX-License-Identifier: MIT
"""The conversations' store, in PostgreSQL (docs/decisions/0031-conversations.md). Each change
that ends a conversation, or forgets one that had not ended, writes its event in its
transaction, to stand or fall with it (docs/decisions/0009-domain-events.md). A statement that
holds more than one conversation holds them in the order of their identifiers first, or skips
those that another holds, so that no two wait for each other. What the conversations took of
their models is each day's, and none of theirs
(docs/decisions/0034-metering-and-the-daily-budget.md)."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BindParameter,
    ColumnElement,
    Row,
    Uuid,
    any_,
    bindparam,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ai_cloud.conversation.db.tables import OUTBOX, conversations, model_use
from ai_cloud.conversation.domain.budget import Kind, Line, Spending
from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.domain.model import Conversation

_COLUMNS = (
    conversations.c.id,
    conversations.c.home_id,
    conversations.c.device_id,
    conversations.c.registered,
    conversations.c.trigger,
    conversations.c.battery,
    conversations.c.charging,
    conversations.c.time_zone,
    conversations.c.languages,
    conversations.c.create_time,
    conversations.c.end_time,
    conversations.c.end_reason,
)
_UNENDED = conversations.c.end_time.is_(None)
# The advisory lock of the budget: a bigint, as PostgreSQL's locks are named by. Another of its
# name would only wait for it.
BUDGET_LOCK = int.from_bytes(hashlib.sha256(b"conversation.budget").digest()[:8], signed=True)


class PostgresStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresTransaction]:
        async with self._engine.begin() as connection:
            yield PostgresTransaction(connection)


class BriefStore(PostgresStore):
    """The store of a process that uses it now and then in a conversation, as it begins, as each
    turn was counted and as it ends: it keeps no connection between two uses, since a
    conversation's agent has a process of its own, and each would hold one of the database's
    (docs/decisions/0032-the-agent-process.md, decision 6). One transaction at a time, since each
    lets go of the engine's connections as it ends."""

    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__(engine)
        self._one = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresTransaction]:
        async with self._one:
            try:
                async with super().transaction() as transaction:
                    yield transaction
            finally:
                await self._engine.dispose()


class PostgresTransaction:
    def __init__(self, connection: AsyncConnection) -> None:
        self._db = connection

    async def end_current(self, device_id: UUID, reason: str, now: datetime) -> int:
        held = await self._held(conversations.c.device_id == device_id, _UNENDED)
        return await self._end_held(held, reason, now)

    async def add(self, conversation: Conversation) -> bool:
        try:
            async with self._db.begin_nested():
                await self._db.execute(
                    insert(conversations).values(
                        id=conversation.id,
                        home_id=conversation.home_id,
                        device_id=conversation.device_id,
                        registered=conversation.registered,
                        trigger=conversation.trigger,
                        battery=conversation.battery,
                        charging=conversation.charging,
                        time_zone=conversation.time_zone,
                        languages=list(conversation.languages),
                        create_time=conversation.create_time,
                    )
                )
        except IntegrityError:
            # pk_conversations: the identifier is taken; ix_conversations_current: the device
            # is in another, which a transaction added since this one ended its last.
            return False
        return True

    async def current(self, device_id: UUID) -> Conversation | None:
        row = (
            await self._db.execute(
                select(*_COLUMNS).where(conversations.c.device_id == device_id, _UNENDED)
            )
        ).first()
        return None if row is None else _conversation(row)

    async def conversation(self, conversation_id: UUID) -> Conversation | None:
        row = (
            await self._db.execute(select(*_COLUMNS).where(conversations.c.id == conversation_id))
        ).first()
        return None if row is None else _conversation(row)

    async def ends(self, conversation_ids: Collection[UUID]) -> dict[UUID, str | None]:
        if not conversation_ids:
            return {}
        rows = await self._db.execute(
            select(conversations.c.id, conversations.c.end_reason).where(
                conversations.c.id == any_(_ids(conversation_ids))
            )
        )
        return {row.id: row.end_reason for row in rows}

    async def end(
        self, conversation_id: UUID, reason: str, now: datetime, *, device_id: UUID | None = None
    ) -> bool:
        which = [conversations.c.id == conversation_id, _UNENDED]
        if device_id is not None:
            which.append(conversations.c.device_id == device_id)
        ended = (
            await self._db.execute(
                update(conversations)
                .where(*which)
                .values(end_time=now, end_reason=reason)
                .returning(conversations.c.device_id)
            )
        ).first()
        if ended is None:
            return False
        await OUTBOX.write(self._db, ConversationEnded(conversation_id, ended.device_id))
        return True

    async def hold_unended(self, conversation_ids: Collection[UUID]) -> set[UUID]:
        return set(
            await self._held(
                conversations.c.id == any_(_ids(conversation_ids)), _UNENDED, skip_locked=True
            )
        )

    async def unended(self, *, after: UUID | None, limit: int) -> list[Conversation]:
        query = select(*_COLUMNS).where(_UNENDED)
        if after is not None:
            query = query.where(conversations.c.id > after)
        rows = await self._db.execute(query.order_by(conversations.c.id).limit(limit))
        return [_conversation(row) for row in rows]

    async def forget_home(self, home_id: UUID) -> tuple[int, int]:
        return await self._forget(conversations.c.home_id == home_id)

    async def forget_registration(
        self, device_id: UUID, registered: datetime, *, skip_locked: bool = False
    ) -> tuple[int, int]:
        return await self._forget(
            conversations.c.device_id == device_id,
            conversations.c.registered == registered,
            skip_locked=skip_locked,
        )

    async def sweep_ended(self, *, before: datetime, limit: int) -> int:
        past = (
            select(conversations.c.id)
            .where(conversations.c.end_time < before)
            .order_by(conversations.c.end_time)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        swept = await self._db.execute(delete(conversations).where(conversations.c.id.in_(past)))
        return swept.rowcount

    async def hold_budget(self) -> None:
        # A statement of its own, so that what the transaction reads next sees what the one that
        # it waited for wrote (drop_ins/adapters/postgres.py, switch). It goes with the
        # transaction.
        await self._db.execute(select(func.pg_advisory_xact_lock(BUDGET_LOCK)))

    async def spending(self, day: date) -> Spending:
        spent = await self._db.scalar(
            select(func.sum(model_use.c.cost)).where(model_use.c.day == day)
        )
        under_way = await self._db.scalar(
            select(func.count()).select_from(conversations).where(_UNENDED)
        )
        return Spending(spent or Decimal(0), under_way or 0)

    async def record(self, day: date, lines: Collection[Line]) -> None:
        given = insert(model_use).values(
            [
                {
                    "day": day,
                    "provider": line.provider,
                    "model": line.model,
                    "kind": line.kind.value,
                    "estimated": line.estimated,
                    "units": line.units,
                    "cost": line.cost,
                }
                for line in lines
            ]
        )
        await self._db.execute(
            given.on_conflict_do_update(
                index_elements=list(model_use.primary_key.columns),
                set_={
                    "units": model_use.c.units + given.excluded.units,
                    "cost": model_use.c.cost + given.excluded.cost,
                },
            )
        )

    async def lines(self, day: date) -> list[Line]:
        rows = await self._db.execute(
            select(model_use).where(model_use.c.day == day).order_by(*model_use.primary_key.columns)
        )
        return [
            Line(row.provider, row.model, Kind(row.kind), row.units, row.cost, row.estimated)
            for row in rows
        ]

    async def _forget(
        self, *which: ColumnElement[bool], skip_locked: bool = False
    ) -> tuple[int, int]:
        """Forget the conversations that ``which`` picks, held first as ``_held`` does, with
        an end's event for each that had not ended: how many had not, and how many went."""
        held = await self._held(*which, skip_locked=skip_locked)
        gone = (
            await self._db.execute(
                delete(conversations)
                .where(conversations.c.id == any_(_ids(held)))
                .returning(conversations.c.id, conversations.c.device_id, conversations.c.end_time)
            )
        ).all()
        unended = [row for row in gone if row.end_time is None]
        for row in unended:
            await OUTBOX.write(self._db, ConversationEnded(row.id, row.device_id))
        return len(unended), len(gone)

    async def _held(self, *which: ColumnElement[bool], skip_locked: bool = False) -> list[UUID]:
        """The conversations that ``which`` picks, held until the transaction ends, in the
        order of their identifiers; with ``skip_locked``, those that no other transaction
        holds."""
        held = await self._db.execute(
            select(conversations.c.id)
            .where(*which)
            .order_by(conversations.c.id)
            .with_for_update(skip_locked=skip_locked)
        )
        return list(held.scalars())

    async def _end_held(self, held: Collection[UUID], reason: str, now: datetime) -> int:
        """End those of ``held``, which the transaction holds, that have not ended."""
        ended = (
            await self._db.execute(
                update(conversations)
                .where(conversations.c.id == any_(_ids(held)), _UNENDED)
                .values(end_time=now, end_reason=reason)
                .returning(conversations.c.id, conversations.c.device_id)
            )
        ).all()
        for row in ended:
            await OUTBOX.write(self._db, ConversationEnded(row.id, row.device_id))
        return len(ended)


def _ids(conversation_ids: Collection[UUID]) -> BindParameter[list[UUID]]:
    # One array, however many: IN would take a parameter for each, and asyncpg takes 32,767
    # at most.
    return bindparam("ids", list(conversation_ids), type_=ARRAY(Uuid))


def _conversation(row: Row[Any]) -> Conversation:
    return Conversation(
        id=row.id,
        home_id=row.home_id,
        device_id=row.device_id,
        registered=row.registered,
        trigger=row.trigger,
        battery=row.battery,
        charging=row.charging,
        time_zone=row.time_zone,
        languages=tuple(row.languages),
        create_time=row.create_time,
        end_time=row.end_time,
        end_reason=row.end_reason,
    )

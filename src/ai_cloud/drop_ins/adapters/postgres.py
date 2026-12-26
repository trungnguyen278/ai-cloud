# SPDX-License-Identifier: MIT
"""Drop In's store, in PostgreSQL (docs/decisions/0020-drop-in.md,
docs/decisions/0021-livekit-rooms.md). Each change that ends a Drop In, or forgets one that
its device did not take, writes its event in its transaction, to stand or fall with it
(docs/decisions/0009-domain-events.md). A statement that holds more than one Drop In holds
them in the order of their identifiers first, or skips those that another holds, so that no
two wait for each other."""

import hashlib
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BindParameter,
    ColumnElement,
    Row,
    Uuid,
    and_,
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

from ai_cloud.drop_ins.db.tables import OUTBOX, SWITCH, drop_ins, switch
from ai_cloud.drop_ins.domain.events import DropInEnded
from ai_cloud.drop_ins.domain.model import Asked, DropIn, Retried

_COLUMNS = (
    drop_ins.c.id,
    drop_ins.c.home_id,
    drop_ins.c.device_id,
    drop_ins.c.device_name,
    drop_ins.c.member_id,
    drop_ins.c.display_name,
    drop_ins.c.create_time,
    drop_ins.c.start_time,
    drop_ins.c.end_time,
    drop_ins.c.end_reason,
)
# Those that have not ended, and those that ended before their device joined: no record.
_UNENDED = drop_ins.c.end_time.is_(None)
_UNSTARTED = and_(drop_ins.c.start_time.is_(None), drop_ins.c.end_time.is_not(None))
# Those that their device took: the records, and those under way.
_TAKEN = drop_ins.c.start_time.is_not(None)
_ENDED = drop_ins.c.end_time.is_not(None)


class PostgresStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresTransaction]:
        async with self._engine.begin() as connection:
            yield PostgresTransaction(connection)


class PostgresTransaction:
    def __init__(self, connection: AsyncConnection) -> None:
        self._db = connection

    # The switch.

    async def switch(self, *, lock: bool) -> bool | None:
        if lock:
            # The switch's advisory lock, shared, which a turn's exclusive one waits for, and
            # which waits for a turn under way or already waiting: PostgreSQL's lock manager
            # queues a request behind a waiter whose lock it conflicts with (lock.c,
            # LockAcquireExtended), so that a stream of starts never holds a turn off. A
            # row's FOR SHARE would: a share of a row that others share skips the turn waiting
            # for it (heapam.c, heap_lock_tuple; the review of #86). The read is a statement of
            # its own, so that its snapshot, taken once the lock is held, sees the turn that
            # it waited for, which a commit shows before it lets its locks go (xact.c,
            # CommitTransaction; PostgreSQL 18, 9.28.10 and 13.3.5, read 2026-12-26).
            await self._db.execute(select(func.pg_advisory_xact_lock_shared(SWITCH_LOCK)))
        found = await self._db.execute(select(switch.c.allowed).where(switch.c.id == SWITCH))
        return found.scalar_one_or_none()

    async def turn(self, on: bool, now: datetime) -> None:
        await self._db.execute(select(func.pg_advisory_xact_lock(SWITCH_LOCK)))
        given = insert(switch).values(id=SWITCH, allowed=on, update_time=now)
        await self._db.execute(
            given.on_conflict_do_update(
                index_elements=[switch.c.id],
                set_={"allowed": given.excluded.allowed, "update_time": given.excluded.update_time},
            )
        )

    # Drop Ins.

    async def hold_idempotency_key(self, account_id: UUID, key: UUID) -> None:
        # An advisory lock, for there may be no row yet, and it goes with the transaction,
        # or with its connection if the process dies.
        await self._db.execute(
            select(func.pg_advisory_xact_lock(idempotency_lock(account_id, key)))
        )

    async def retried(self, account_id: UUID, key: UUID, *, since: datetime) -> Retried | None:
        row = (
            await self._db.execute(
                select(*_COLUMNS, drop_ins.c.fingerprint)
                .where(
                    drop_ins.c.account_id == account_id,
                    drop_ins.c.idempotency_key == key,
                    drop_ins.c.create_time >= since,
                    ~_UNSTARTED,
                )
                .order_by(drop_ins.c.create_time.desc())
                .limit(1)
            )
        ).first()
        return None if row is None else Retried(_drop_in(row), row.fingerprint)

    async def add(self, drop_in: DropIn, asked: Asked) -> bool:
        try:
            async with self._db.begin_nested():
                await self._db.execute(
                    insert(drop_ins).values(
                        id=drop_in.id,
                        home_id=drop_in.home_id,
                        device_id=drop_in.device_id,
                        device_name=drop_in.device_name,
                        member_id=drop_in.member_id,
                        display_name=drop_in.display_name,
                        account_id=asked.account_id,
                        session_id=asked.session_id,
                        idempotency_key=asked.idempotency_key,
                        fingerprint=asked.fingerprint,
                        create_time=drop_in.create_time,
                    )
                )
        except IntegrityError:
            # ix_drop_ins_current: the device holds another.
            return False
        return True

    async def drop_in(self, drop_in_id: UUID) -> DropIn | None:
        row = (await self._db.execute(select(*_COLUMNS).where(drop_ins.c.id == drop_in_id))).first()
        return None if row is None else _drop_in(row)

    async def current(self, device_id: UUID) -> DropIn | None:
        row = (
            await self._db.execute(
                select(*_COLUMNS).where(drop_ins.c.device_id == device_id, _UNENDED)
            )
        ).first()
        return None if row is None else _drop_in(row)

    async def ends(self, drop_in_ids: Collection[UUID]) -> dict[UUID, str | None]:
        if not drop_in_ids:
            return {}
        rows = await self._db.execute(
            select(drop_ins.c.id, drop_ins.c.end_reason).where(
                drop_ins.c.id == any_(_ids(drop_in_ids))
            )
        )
        return {row.id: row.end_reason for row in rows}

    async def start(self, drop_in_id: UUID, now: datetime) -> bool:
        started = await self._db.execute(
            update(drop_ins)
            .where(drop_ins.c.id == drop_in_id, drop_ins.c.start_time.is_(None), _UNENDED)
            .values(start_time=now)
        )
        return started.rowcount == 1

    async def end(
        self,
        drop_in_id: UUID,
        reason: str,
        now: datetime,
        *,
        device_id: UUID | None = None,
        by_device: bool = False,
    ) -> bool:
        which = [drop_ins.c.id == drop_in_id, _UNENDED]
        if device_id is not None:
            which.append(drop_ins.c.device_id == device_id)
        values: dict[str, Any] = {"end_time": now, "end_reason": reason}
        if by_device:
            values["start_time"] = func.coalesce(drop_ins.c.start_time, now)
        ended = (
            await self._db.execute(
                update(drop_ins).where(*which).values(**values).returning(drop_ins.c.device_id)
            )
        ).first()
        if ended is None:
            return False
        await OUTBOX.write(self._db, DropInEnded(drop_in_id, ended.device_id))
        return True

    async def end_all(self, reason: str, now: datetime) -> int:
        return await self._end_held(await self._held(_UNENDED), reason, now)

    async def end_member(self, home_id: UUID, member_id: UUID, reason: str, now: datetime) -> int:
        held = await self._held(
            drop_ins.c.home_id == home_id, drop_ins.c.member_id == member_id, _UNENDED
        )
        return await self._end_held(held, reason, now)

    async def end_session(self, session_id: UUID, reason: str, now: datetime) -> int:
        held = await self._held(drop_ins.c.session_id == session_id, _UNENDED)
        return await self._end_held(held, reason, now)

    async def records(
        self, home_id: UUID, *, member_id: UUID | None, before: UUID | None, limit: int
    ) -> list[DropIn]:
        query = select(*_COLUMNS).where(drop_ins.c.home_id == home_id, _TAKEN)
        if member_id is not None:
            query = query.where(drop_ins.c.member_id == member_id)
        if before is not None:
            query = query.where(drop_ins.c.id < before)
        # UUIDv7: the newest asked for first.
        rows = await self._db.execute(query.order_by(drop_ins.c.id.desc()).limit(limit))
        return [_drop_in(row) for row in rows]

    async def delete_record(self, drop_in_id: UUID, reason: str, now: datetime) -> bool:
        held = await self._held(drop_ins.c.id == drop_in_id, _TAKEN)
        if not held:
            return False
        await self._end_held(held, reason, now)
        # No record any more, but its end, for its device's session: sweep_unstarted's.
        await self._db.execute(
            update(drop_ins).where(drop_ins.c.id == drop_in_id).values(start_time=None)
        )
        return True

    async def delete_ended(self, home_id: UUID) -> int:
        # Held first, in the order of their identifiers, and waited for while another holds
        # one, so that a list read once this commits holds none of them.
        held = await self._held(drop_ins.c.home_id == home_id, _TAKEN, _ENDED)
        deleted = await self._db.execute(
            update(drop_ins).where(drop_ins.c.id == any_(_ids(held))).values(start_time=None)
        )
        return deleted.rowcount

    async def hold_unended(self, drop_in_ids: Collection[UUID]) -> set[UUID]:
        return set(
            await self._held(drop_ins.c.id == any_(_ids(drop_in_ids)), _UNENDED, skip_locked=True)
        )

    async def forget_home(self, home_id: UUID) -> tuple[int, int]:
        held = await self._held(drop_ins.c.home_id == home_id)
        gone = (
            await self._db.execute(
                delete(drop_ins)
                .where(drop_ins.c.id == any_(_ids(held)))
                .returning(drop_ins.c.id, drop_ins.c.device_id, drop_ins.c.end_time)
            )
        ).all()
        unended = [row for row in gone if row.end_time is None]
        for row in unended:
            await OUTBOX.write(self._db, DropInEnded(row.id, row.device_id))
        return len(unended), len(gone)

    async def forget_unstarted(self, drop_in_id: UUID) -> bool:
        forgotten = (
            await self._db.execute(
                delete(drop_ins)
                .where(drop_ins.c.id == drop_in_id, drop_ins.c.start_time.is_(None))
                .returning(drop_ins.c.device_id, drop_ins.c.end_time)
            )
        ).first()
        if forgotten is None or forgotten.end_time is not None:
            return False  # one that the cloud ended has its event already
        # Its room closes.
        await OUTBOX.write(self._db, DropInEnded(drop_in_id, forgotten.device_id))
        return True

    async def end_abandoned(
        self, reason: str, now: datetime, *, before: datetime, limit: int
    ) -> int:
        abandoned = (
            select(drop_ins.c.id)
            .where(drop_ins.c.start_time.is_(None), _UNENDED, drop_ins.c.create_time < before)
            .order_by(drop_ins.c.create_time)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        ended = (
            await self._db.execute(
                update(drop_ins)
                .where(drop_ins.c.id.in_(abandoned), _UNENDED)
                .values(end_time=now, end_reason=reason)
                .returning(drop_ins.c.id, drop_ins.c.device_id)
            )
        ).all()
        for row in ended:
            await OUTBOX.write(self._db, DropInEnded(row.id, row.device_id))
        return len(ended)

    async def sweep_unstarted(self, *, before: datetime, limit: int) -> int:
        unstarted = (
            select(drop_ins.c.id)
            .where(_UNSTARTED, drop_ins.c.end_time < before)
            .order_by(drop_ins.c.end_time)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        swept = await self._db.execute(delete(drop_ins).where(drop_ins.c.id.in_(unstarted)))
        return swept.rowcount

    async def sweep_records(self, *, before: datetime, limit: int) -> int:
        past = (
            select(drop_ins.c.id)
            .where(_TAKEN, drop_ins.c.end_time < before)
            .order_by(drop_ins.c.end_time)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        swept = await self._db.execute(delete(drop_ins).where(drop_ins.c.id.in_(past)))
        return swept.rowcount

    async def _held(self, *which: ColumnElement[bool], skip_locked: bool = False) -> list[UUID]:
        """The Drop Ins that ``which`` picks, held until the transaction ends, in the order of
        their identifiers; with ``skip_locked``, those that no other transaction holds."""
        held = await self._db.execute(
            select(drop_ins.c.id)
            .where(*which)
            .order_by(drop_ins.c.id)
            .with_for_update(skip_locked=skip_locked)
        )
        return list(held.scalars())

    async def _end_held(self, held: Collection[UUID], reason: str, now: datetime) -> int:
        """End those of ``held``, which the transaction holds, that have not ended."""
        ended = (
            await self._db.execute(
                update(drop_ins)
                .where(drop_ins.c.id == any_(_ids(held)), _UNENDED)
                .values(end_time=now, end_reason=reason)
                .returning(drop_ins.c.id, drop_ins.c.device_id)
            )
        ).all()
        for row in ended:
            await OUTBOX.write(self._db, DropInEnded(row.id, row.device_id))
        return len(ended)

    async def unended(self, *, after: UUID | None, limit: int) -> list[DropIn]:
        query = select(*_COLUMNS).where(_UNENDED)
        if after is not None:
            query = query.where(drop_ins.c.id > after)
        rows = await self._db.execute(query.order_by(drop_ins.c.id).limit(limit))
        return [_drop_in(row) for row in rows]


def _ids(drop_in_ids: Collection[UUID]) -> BindParameter[list[UUID]]:
    # One array, however many: IN would take a parameter for each, and asyncpg takes 32,767
    # at most.
    return bindparam("ids", list(drop_in_ids), type_=ARRAY(Uuid))


def _drop_in(row: Row[Any]) -> DropIn:
    return DropIn(
        id=row.id,
        home_id=row.home_id,
        device_id=row.device_id,
        device_name=row.device_name,
        member_id=row.member_id,
        display_name=row.display_name,
        create_time=row.create_time,
        start_time=row.start_time,
        end_time=row.end_time,
        end_reason=row.end_reason,
    )


def _lock(name: bytes) -> int:
    """An advisory lock's name: a bigint, as PostgreSQL's locks are named by. Two that share
    one would only wait for each other."""
    return int.from_bytes(hashlib.sha256(name).digest()[:8], signed=True)


# The advisory lock of the service's switch, which a turn holds alone and a start shares.
SWITCH_LOCK = _lock(b"drop_ins.switch")


def idempotency_lock(account_id: UUID, key: UUID) -> int:
    """The advisory lock of an account's Idempotency-Key, for its Drop Ins: a bigint, as
    PostgreSQL's locks are named by. Two that share one would only wait for each other."""
    return _lock(b"drop_ins.idempotency_key\0" + account_id.bytes + key.bytes)

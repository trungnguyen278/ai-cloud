# SPDX-License-Identifier: MIT
"""The devices' store, in PostgreSQL (docs/decisions/0008-data-and-tokens.md)."""

import hashlib
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    Column,
    ColumnElement,
    Row,
    Table,
    Text,
    Uuid,
    any_,
    bindparam,
    cast,
    delete,
    func,
    insert,
    select,
    tuple_,
)
from sqlalchemy import update as _update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ai_cloud.devices.db.tables import (
    OUTBOX,
    capabilities,
    challenges,
    devices,
    idempotency_keys,
    keys,
)
from ai_cloud.devices.domain.capabilities import Capability
from ai_cloud.devices.domain.events import DeviceRemoved
from ai_cloud.devices.domain.holds import Bond
from ai_cloud.devices.domain.model import (
    Answer,
    Carried,
    Challenge,
    Choices,
    Description,
    Device,
    DeviceKey,
    FirstAnswer,
    HeldKey,
    Kept,
    Reported,
    UpdateReport,
)
from ai_cloud.shared.app_api import IdempotencyKey
from ai_cloud.shared.database import delete_some

_UNIQUE_VIOLATION = "23505"  # PostgreSQL's SQLSTATE for unique_violation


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

    async def hold_home(self, home_id: UUID) -> None:
        # An advisory lock, for the home is the accounts' row, and it may have no device yet.
        await self._db.execute(select(func.pg_advisory_xact_lock(home_lock(home_id))))

    # Challenges.

    async def add_challenge(self, challenge_hash: bytes, challenge: Challenge) -> None:
        await self._db.execute(
            insert(challenges).values(
                hash=challenge_hash,
                home_id=challenge.home_id,
                account_id=challenge.account_id,
                create_time=challenge.create_time,
                expire_time=challenge.expire_time,
            )
        )

    async def use_challenge(
        self, challenge_hash: bytes, home_id: UUID, account_id: UUID, now: datetime
    ) -> bool:
        used = await self._db.execute(
            delete(challenges).where(
                challenges.c.hash == challenge_hash,
                challenges.c.home_id == home_id,
                challenges.c.account_id == account_id,
                challenges.c.expire_time > now,
            )
        )
        return used.rowcount == 1

    async def forget_challenge(self, challenge_hash: bytes) -> None:
        await self._db.execute(delete(challenges).where(challenges.c.hash == challenge_hash))

    async def sweep_expired_challenges(self, *, now: datetime, limit: int) -> int:
        return await delete_some(self._db, challenges, challenges.c.expire_time <= now, limit=limit)

    # Devices.

    async def device(self, device_id: UUID) -> Device | None:
        row = (
            await self._db.execute(select(devices).where(devices.c.id == device_id))
        ).one_or_none()
        return None if row is None else _device(row)

    async def hold_device(self, device_id: UUID) -> Device | None:
        row = (
            await self._db.execute(
                select(devices).where(devices.c.id == device_id).with_for_update()
            )
        ).one_or_none()
        return None if row is None else _device(row)

    async def save_name(self, device: Device) -> None:
        await self._db.execute(
            _update(devices)
            .where(devices.c.id == device.id)
            .values(name=device.name, version=device.version)
        )

    async def save_bond(self, device_id: UUID, bond: Bond) -> None:
        await self._db.execute(
            _update(devices).where(devices.c.id == device_id).values(**_bond(bond))
        )

    async def key_holder(self, thumbprint: str) -> UUID | None:
        found = await self._db.execute(
            select(keys.c.device_id).where(keys.c.thumbprint == thumbprint)
        )
        return found.scalar_one_or_none()

    async def device_key(self, thumbprint: str) -> HeldKey | None:
        row = (
            await self._db.execute(
                select(keys.c.device_id, keys.c.jwk).where(keys.c.thumbprint == thumbprint)
            )
        ).one_or_none()
        return None if row is None else HeldKey(row.device_id, row.jwk)

    async def devices(self, home_id: UUID, *, after: UUID | None, limit: int) -> list[Device]:
        query = select(devices).where(devices.c.home_id == home_id)
        if after is not None:
            query = query.where(devices.c.id > after)
        found = await self._db.execute(query.order_by(devices.c.id).limit(limit))
        return [_device(row) for row in found]

    async def count_devices(self, home_id: UUID) -> int:
        found = await self._db.execute(
            select(func.count()).select_from(devices).where(devices.c.home_id == home_id)
        )
        return found.scalar_one()

    async def describe(
        self,
        device_id: UUID,
        registered: datetime,
        description: Description,
        link: tuple[int, int],
        reported: Reported,
    ) -> Kept | None:
        said = {
            "kind": description.kind,
            "model": description.model,
            "software": description.software,
            "link_major": link[0],
            "link_minor": link[1],
            # A hello says all of it: what it lacks, the device no longer has.
            "update_report": None,
            "drop_in": None,
            "allowed_classes": None,
            "setup_open": None,
        }
        described = await self._db.execute(
            _update(devices)
            .where(devices.c.id == device_id, devices.c.create_time == registered)
            .values(said | _reported(reported))
            .returning(devices.c.chosen_channel, devices.c.chosen_automatic)
        )
        row = described.one_or_none()
        if row is None:
            return None
        return Kept(Choices(row.chosen_channel, row.chosen_automatic))

    async def report(self, device_id: UUID, registered: datetime, reported: Reported) -> bool:
        done = await self._db.execute(
            _update(devices)
            .where(devices.c.id == device_id, devices.c.create_time == registered)
            .values(**_reported(reported))
        )
        return done.rowcount == 1

    async def keep_session(
        self, device_id: UUID, registered: datetime, link: tuple[int, int], carried: Carried
    ) -> None:
        kept: dict[str, Any] = {"session_major": link[0], "session_minor": link[1]}
        if not carried.update:
            kept |= {"update_report": None, "chosen_channel": None, "chosen_automatic": None}
        if not carried.drop_in:
            kept["drop_in"] = None
        if not carried.setup:
            kept["setup_open"] = None
        await self._db.execute(
            _update(devices)
            .where(devices.c.id == device_id, devices.c.create_time == registered)
            .values(kept)
        )

    async def keep_capabilities(
        self, device_id: UUID, registered: datetime, definitions: Sequence[dict[str, Any]]
    ) -> None:
        # The device first, held against its deletion, which would otherwise come between this
        # read and the row that names it: a removal waits for this, then takes the row too.
        held = await self._db.execute(
            select(devices.c.id)
            .where(devices.c.id == device_id, devices.c.create_time == registered)
            .with_for_update(read=True, key_share=True)
        )
        if held.first() is None:
            return
        said = upsert(capabilities).values(
            device_id=device_id, definitions=list(definitions), update_time=func.now()
        )
        await self._db.execute(
            said.on_conflict_do_update(
                index_elements=[capabilities.c.device_id],
                set_={
                    "definitions": said.excluded.definitions,
                    "update_time": said.excluded.update_time,
                },
                # Every session reads the catalogue, which seldom changed: the same writes no row.
                where=cast(capabilities.c.definitions, Text)
                != cast(said.excluded.definitions, Text),
            )
        )

    async def capabilities(self, device_id: UUID) -> tuple[Capability, ...]:
        found = await self._db.execute(
            select(capabilities.c.definitions).where(capabilities.c.device_id == device_id)
        )
        return tuple(Capability(definition) for definition in found.scalar_one_or_none() or ())

    async def registrations(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        # One array, however many devices a replica holds: IN would take a parameter for each,
        # and asyncpg takes 32,767 at most.
        ids = bindparam("ids", list(device_ids), type_=ARRAY(Uuid))
        found = await self._db.execute(
            select(devices.c.id, devices.c.create_time).where(devices.c.id == any_(ids))
        )
        return {row.id: row.create_time for row in found}

    async def add_device(self, device: Device, key: DeviceKey) -> bool:
        try:
            # A savepoint, so that a conflict leaves the transaction usable.
            async with self._db.begin_nested():
                await self._db.execute(
                    insert(devices).values(
                        id=device.id,
                        home_id=device.home_id,
                        create_time=device.create_time,
                        name=device.name,
                        version=device.version,
                        **_bond(device.bond),
                    )
                )
                await self._db.execute(
                    insert(keys).values(
                        thumbprint=key.thumbprint,
                        device_id=device.id,
                        jwk=key.jwk,
                        create_time=device.create_time,
                    )
                )
        except IntegrityError as error:
            if _unique_violation(error):
                return False
            raise
        return True

    async def remove_device(self, home_id: UUID, device_id: UUID) -> bool:
        # The first answers that show it before the device, in the order of every forgetting.
        # An answer shows a device of its own home only.
        await self._forget(
            idempotency_keys,
            idempotency_keys.c.device_id == device_id,
            idempotency_keys.c.home_id == home_id,
        )
        removed = (
            await self._db.execute(
                delete(devices)
                .where(devices.c.id == device_id, devices.c.home_id == home_id)
                .returning(devices.c.create_time)
            )
        ).first()
        if removed is None:
            return False
        await OUTBOX.write(self._db, DeviceRemoved(device_id, home_id, removed.create_time))
        return True

    # What goes with a home, a person's place in it, or an account. The challenges first: a
    # registration that used one holds it until it ends, so this waits for it, and what is read
    # next includes what it added. One that comes later finds its challenge gone, and adds
    # nothing. Then the first answers, then the devices, which their answers would otherwise
    # hold through their foreign key.

    async def forget_home(self, home_id: UUID) -> list[UUID]:
        await self._forget(challenges, challenges.c.home_id == home_id)
        await self._forget(idempotency_keys, idempotency_keys.c.home_id == home_id)
        revoked = await self._forget(
            devices, devices.c.home_id == home_id, also=(devices.c.create_time,)
        )
        for device_id, registered in revoked:
            await OUTBOX.write(self._db, DeviceRemoved(device_id, home_id, registered))
        return [device_id for device_id, _ in revoked]

    async def forget_member(self, home_id: UUID, account_id: UUID) -> None:
        await self._forget(
            challenges, challenges.c.home_id == home_id, challenges.c.account_id == account_id
        )
        await self._forget(
            idempotency_keys,
            idempotency_keys.c.home_id == home_id,
            idempotency_keys.c.account_id == account_id,
        )

    async def forget_account(self, account_id: UUID) -> None:
        await self._forget(challenges, challenges.c.account_id == account_id)
        await self._forget(idempotency_keys, idempotency_keys.c.account_id == account_id)

    async def _forget(
        self, table: Table, *where: ColumnElement[bool], also: Sequence[Column[Any]] = ()
    ) -> list[tuple[Any, ...]]:
        """Delete the rows of ``table`` that match ``where``, holding them first in the order
        of their primary key; the primary keys of those it deleted, each followed by its
        columns ``also``. Two transactions that forget some of the same rows, as an owner's
        account and its home do at once, then take them in one order, and never wait for each
        other in a circle. Deleting through an index would take them in that index's order."""
        key = list(table.primary_key.columns)
        held = await self._db.execute(
            select(*key, *also).where(*where).order_by(*key).with_for_update()
        )
        rows = [tuple(row) for row in held]
        if rows:
            await self._db.execute(
                delete(table).where(tuple_(*key).in_([row[: len(key)] for row in rows]))
            )
        return rows

    # The first answers to requests with an Idempotency-Key.

    async def hold_idempotency_key(self, account_id: UUID, key: UUID) -> bool:
        # An advisory lock, for there may be no row yet, and it goes with the transaction,
        # or with its connection if the process dies.
        held = await self._db.execute(
            select(func.pg_try_advisory_xact_lock(idempotency_lock(account_id, key)))
        )
        return held.scalar_one()

    async def first_answer(
        self, account_id: UUID, key: UUID, *, since: datetime
    ) -> FirstAnswer | None:
        row = (
            await self._db.execute(
                select(
                    idempotency_keys.c.fingerprint,
                    idempotency_keys.c.status,
                    idempotency_keys.c.answer,
                ).where(
                    idempotency_keys.c.account_id == account_id,
                    idempotency_keys.c.key == key,
                    idempotency_keys.c.create_time >= since,
                )
            )
        ).one_or_none()
        return None if row is None else FirstAnswer(row.fingerprint, Answer(row.status, row.answer))

    async def add_first_answer(
        self,
        account_id: UUID,
        key: IdempotencyKey,
        home_id: UUID,
        device_id: UUID | None,
        answer: Answer,
        now: datetime,
    ) -> None:
        kept: dict[str, Any] = {
            "fingerprint": key.fingerprint,
            "home_id": home_id,
            "device_id": device_id,
            "status": answer.status,
            "answer": answer.body,
            "create_time": now,
        }
        await self._db.execute(
            upsert(idempotency_keys)
            .values(account_id=account_id, key=key.key, **kept)
            .on_conflict_do_update(
                index_elements=[idempotency_keys.c.account_id, idempotency_keys.c.key],
                set_=kept,
            )
        )

    async def sweep_first_answers(self, *, before: datetime, limit: int) -> int:
        return await delete_some(
            self._db, idempotency_keys, idempotency_keys.c.create_time < before, limit=limit
        )


def home_lock(home_id: UUID) -> int:
    """The advisory lock under which a home's devices change."""
    return _lock(b"devices.home", home_id.bytes)


def idempotency_lock(account_id: UUID, key: UUID) -> int:
    """The advisory lock of an account's Idempotency-Key, for the devices' requests."""
    return _lock(b"devices.idempotency_key", account_id.bytes + key.bytes)


def _lock(name: bytes, value: bytes) -> int:
    """An advisory lock's name: a bigint, as PostgreSQL's locks are named by. Two that share
    one would only wait for each other."""
    digest = hashlib.sha256(name + b"\0" + value).digest()
    return int.from_bytes(digest[:8], signed=True)


def _device(row: Row[Any]) -> Device:
    described = row.kind is not None and row.model is not None and row.software is not None
    spoken = row.link_major is not None and row.link_minor is not None
    sessioned = row.session_major is not None and row.session_minor is not None
    return Device(
        id=row.id,
        home_id=row.home_id,
        create_time=row.create_time,
        description=Description(row.kind, row.model, row.software) if described else None,
        name=row.name,
        version=row.version,
        link=(row.link_major, row.link_minor) if spoken else None,
        session_link=(row.session_major, row.session_minor) if sessioned else None,
        update=None if row.update_report is None else UpdateReport.read(row.update_report),
        drop_in=row.drop_in,
        allowed_classes=None if row.allowed_classes is None else tuple(row.allowed_classes),
        setup=row.setup_open,
        bond=Bond(
            row.registration_hash,
            row.registration_named,
            row.held,
            row.held_registration_hash,
        ),
    )


def _bond(bond: Bond) -> dict[str, Any]:
    """The columns that keep ``bond``."""
    return {
        "registration_hash": bond.registration,
        "registration_named": bond.named,
        "held": bond.held,
        "held_registration_hash": bond.held_registration,
    }


def _reported(reported: Reported) -> dict[str, Any]:
    """The columns that ``reported`` sets: each part that it holds, and of its owner's choices
    those that it reports as the owner's. Another keeps what it had."""
    columns: dict[str, Any] = {}
    if (update := reported.update) is not None:
        columns["update_report"] = update.fields()
        columns |= {f"chosen_{name}": value for name, value in update.chosen().fields().items()}
    if reported.drop_in is not None:
        columns["drop_in"] = reported.drop_in
    if reported.allowed_classes is not None:
        columns["allowed_classes"] = list(reported.allowed_classes)
    if reported.setup is not None:
        columns["setup_open"] = reported.setup
    return columns


def _unique_violation(error: IntegrityError) -> bool:
    return getattr(error.orig, "sqlstate", None) == _UNIQUE_VIOLATION

# SPDX-License-Identifier: MIT
"""What the worker does for Drop In (docs/decisions/0016-sweeps.md,
docs/decisions/0021-livekit-rooms.md): each end has the device's session checked and closes the
room, and the sweeps end or forget the Drop Ins that nothing holds any more, and the records past
their time, and nothing else."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app_api import Cloud
from drop_in_rows import added, why
from rooms import Rooms
from sqlalchemy import text

from ai_cloud.devices.api import EndReason
from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.domain.events import DropInEnded
from ai_cloud.drop_ins.domain.model import DropIn
from ai_cloud.drop_ins.service import Closings, Sweeps
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio


@dataclass
class Registry:
    """The devices that their homes hold, and the checks asked of their sessions."""

    devices: set[UUID] = field(default_factory=set)
    checked: list[set[UUID]] = field(default_factory=list)

    async def registered(self, device_ids: Collection[UUID]) -> set[UUID]:
        return self.devices & set(device_ids)

    async def check(self, device_ids: Collection[UUID]) -> None:
        self.checked.append(set(device_ids))


@pytest.fixture
async def store(cloud: Cloud) -> AsyncIterator[PostgresStore]:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield PostgresStore(engine)
    finally:
        await engine.dispose()


def sweeping(cloud: Cloud, store: PostgresStore, registry: Registry, rooms: Rooms | None) -> Sweeps:
    return Sweeps(cloud.settings.drop_ins, store, registry, rooms)


@pytest.mark.parametrize("served", [True, False], ids=["rooms", "no server"])
async def test_an_end_checks_the_device_then_closes_its_room(cloud, store, served) -> None:
    """Each step may run twice, to the same end."""
    rooms = Rooms() if served else None
    registry = Registry()
    closings = Closings(rooms, registry)
    drop_in = await added(store)
    ended = DropInEnded(drop_in.id, drop_in.device_id)
    event = Event(
        uuid.uuid7(),
        "/drop_ins",
        DropInEnded.TYPE,
        str(drop_in.id),
        datetime.now(UTC),
        ended.data(),
    )
    for _ in range(2):
        await closings.drop_in_ended(event)
    assert registry.checked == [{drop_in.device_id}] * 2
    if rooms is not None:
        assert rooms.closed == [str(drop_in.id)] * 2


async def test_the_abandoned_drop_ins_end_error_and_no_other(cloud, store) -> None:
    """Past abandoned_after, and not before: one ten seconds short of it lasts."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    abandoned = await added(store, started=False)
    waited_for = await added(store, started=False)
    live = await added(store)
    after = timedelta(seconds=cloud.settings.drop_ins.abandoned_after)
    moment = datetime.now(UTC)
    await cloud.sql(
        "UPDATE drop_ins.drop_ins SET create_time = :before WHERE id IN (:abandoned, :live)",
        before=moment - after - timedelta(seconds=1),
        abandoned=abandoned.id,
        live=live.id,
    )
    await cloud.sql(
        "UPDATE drop_ins.drop_ins SET create_time = :short WHERE id = :waited_for",
        short=moment - after + timedelta(seconds=10),
        waited_for=waited_for.id,
    )
    assert await sweeps.abandoned(1000) == 1
    assert await sweeps.abandoned(1000) == 0
    assert await why(cloud, abandoned) == "error"
    assert await why(cloud, waited_for) is None
    assert await why(cloud, live) is None


async def test_the_drop_ins_that_ended_before_their_device_joined_go_past_their_time(
    cloud, store
) -> None:
    """Past unstarted_retention, and not before: one a minute short of it stays."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    unstarted = await added(store, started=False)
    recent = await added(store, started=False)
    record = await added(store)
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        for drop_in in (unstarted, recent, record):
            assert await transaction.end(drop_in.id, EndReason.ERROR, moment)
    retention = timedelta(seconds=cloud.settings.drop_ins.unstarted_retention)
    await cloud.sql(
        "UPDATE drop_ins.drop_ins SET end_time = :before WHERE id IN (:unstarted, :record)",
        before=moment - retention - timedelta(seconds=1),
        unstarted=unstarted.id,
        record=record.id,
    )
    await cloud.sql(
        "UPDATE drop_ins.drop_ins SET end_time = :short WHERE id = :recent",
        short=moment - retention + timedelta(minutes=1),
        recent=recent.id,
    )
    assert await sweeps.unstarted(1000) == 1
    assert await sweeps.unstarted(1000) == 0
    assert await why(cloud, unstarted) == "gone"
    assert await why(cloud, recent) == "error"
    # A record goes after drop_in_retention, which this sweep does not read.
    assert await why(cloud, record) == "error"


async def aged(cloud: Cloud, drop_in: DropIn, end_time: datetime) -> None:
    await cloud.sql(
        "UPDATE drop_ins.drop_ins SET end_time = :end_time WHERE id = :id",
        end_time=end_time,
        id=drop_in.id,
    )


async def test_the_records_go_past_drop_in_retention(cloud, store) -> None:
    """Counted from their end, the oldest first, a batch at a time: one a minute short of it
    stays, and so do those under way, and those that ended before their device joined, which
    are no record and go sooner (the app API 1.17, Dropping in: "Each goes after
    drop_in_retention"; PRIV-4)."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    old, older, recent, live = [await added(store) for _ in range(4)]
    unstarted = await added(store, started=False)
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        for drop_in in (old, older, recent, unstarted):
            assert await transaction.end(drop_in.id, EndReason.USER, moment)
    past = moment - timedelta(seconds=cloud.settings.drop_ins.drop_in_retention)
    await aged(cloud, old, past - timedelta(seconds=1))
    await aged(cloud, older, past - timedelta(days=1))
    await aged(cloud, recent, past + timedelta(minutes=1))
    await aged(cloud, unstarted, past - timedelta(days=1))
    assert await sweeps.records(1) == 1
    assert await why(cloud, older) == "gone"
    assert await why(cloud, old) == "user"
    assert await sweeps.records(1000) == 1
    assert await sweeps.records(1000) == 0
    assert [await why(cloud, each) for each in (old, recent, live, unstarted)] == [
        "gone",
        "user",
        None,
        "user",
    ]


@pytest.mark.parametrize("lock", ["FOR UPDATE", "FOR KEY SHARE"])
async def test_the_records_sweep_skips_what_another_transaction_holds(cloud, store, lock) -> None:
    """A record that a deletion holds, or another transaction with the weakest lock that the
    sweep's own conflicts with, is left to a later pass, without a wait
    (docs/decisions/0016-sweeps.md)."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    held, free = await added(store), await added(store)
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        for drop_in in (held, free):
            assert await transaction.end(drop_in.id, EndReason.USER, moment)
    past = moment - timedelta(seconds=cloud.settings.drop_ins.drop_in_retention)
    for drop_in in (held, free):
        await aged(cloud, drop_in, past - timedelta(seconds=1))
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text(f"SELECT 1 FROM drop_ins.drop_ins WHERE id = :id {lock}"),
                {"id": held.id},
            )
            assert await asyncio.wait_for(sweeps.records(1000), 5) == 1
            await holder.rollback()
    finally:
        await engine.dispose()
    assert (await why(cloud, held), await why(cloud, free)) == ("user", "gone")
    assert await sweeps.records(1000) == 1
    assert await why(cloud, held) == "gone"


@pytest.mark.parametrize("limit", [1, 1000])
async def test_the_orphans_end_as_what_went_says(cloud, store, limit) -> None:
    """A Drop In on a device that its home no longer holds ends not_allowed; one under way in
    a room that LiveKit closed, error; the others last, one that waits for its device too,
    whose room its request may not have opened yet. ``limit`` at a time, all of them."""
    rooms, registry = Rooms(), Registry()
    sweeps = sweeping(cloud, store, registry, rooms)
    removed, closed, in_room = await added(store), await added(store), await added(store)
    pending = await added(store, started=False)
    registry.devices = {closed.device_id, in_room.device_id, pending.device_id}
    rooms.opened = [str(in_room.id)]
    assert await sweeps.orphans(limit) == 2
    assert await sweeps.orphans(limit) == 0
    assert await why(cloud, removed) == "not_allowed"
    assert await why(cloud, closed) == "error"
    assert await why(cloud, in_room) is None
    assert await why(cloud, pending) is None


async def test_with_no_server_every_drop_in_ends_not_allowed(cloud, store) -> None:
    """As the switch's turn off ends them: the service then allows none."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, None)
    live, pending = await added(store), await added(store, started=False)
    registry.devices = {live.device_id, pending.device_id}
    assert await sweeps.orphans(1) == 2
    assert await why(cloud, live) == "not_allowed"
    assert await why(cloud, pending) == "not_allowed"


@pytest.mark.parametrize("lock", ["FOR NO KEY UPDATE", "FOR KEY SHARE"])
async def test_the_orphans_skip_what_another_transaction_holds(cloud, store, lock) -> None:
    """A Drop In that another transaction holds, as an end's UPDATE does, or with the weakest
    lock that the sweep's own conflicts with, is left to a later pass, without a wait: the
    others end (docs/decisions/0016-sweeps.md)."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, Rooms())
    held, free = await added(store), await added(store)
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text(f"SELECT 1 FROM drop_ins.drop_ins WHERE id = :id {lock}"),
                {"id": held.id},
            )
            assert await asyncio.wait_for(sweeps.orphans(1000), 5) == 1
            await holder.rollback()
    finally:
        await engine.dispose()
    assert await why(cloud, held) is None
    assert await why(cloud, free) == "not_allowed"
    assert await sweeps.orphans(1000) == 1
    assert await why(cloud, held) == "not_allowed"


async def test_the_ends_of_more_drop_ins_than_a_statement_takes_parameters(store) -> None:
    """A session's check asks for the ends of what it holds, in one statement whatever their
    number: past asyncpg's 32,767 parameters too."""
    drop_in = await added(store)
    many = [uuid.uuid7() for _ in range(40_000)] + [drop_in.id]
    async with store.transaction() as transaction:
        assert await transaction.ends(many) == {drop_in.id: None}

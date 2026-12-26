# SPDX-License-Identifier: MIT
"""What the worker does for the conversations (docs/decisions/0016-sweeps.md,
docs/decisions/0031-conversations.md): each end has the device's session checked and closes
the room, and the sweeps end the conversations that nothing holds any more, and forget those
past their time, and nothing else; and the store's own steps that no request shows."""

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app_api import Cloud
from conversation_rows import added, ends_written, why
from rooms import Rooms
from sqlalchemy import text

from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.service import Closings, Sweeps
from ai_cloud.devices.api import EndReason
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
    return Sweeps(cloud.settings.conversation, store, registry, rooms)


def opened_before(cloud: Cloud, seconds: float = 1) -> datetime:
    """A moment ``seconds`` before opening_time ago."""
    opening = timedelta(seconds=cloud.settings.conversation.opening_time)
    return datetime.now(UTC) - opening - timedelta(seconds=seconds)


@pytest.mark.parametrize("served", [True, False], ids=["rooms", "no server"])
async def test_an_end_checks_the_device_then_closes_its_room(cloud, store, served) -> None:
    """Each step may run twice, to the same end."""
    rooms = Rooms() if served else None
    registry = Registry()
    closings = Closings(rooms, registry)
    conversation = await added(store)
    ended = ConversationEnded(conversation.id, conversation.device_id)
    event = Event(
        uuid.uuid7(),
        "/conversation",
        ConversationEnded.TYPE,
        ended.subject,
        datetime.now(UTC),
        ended.data(),
    )
    for _ in range(2):
        await closings.conversation_ended(event)
    assert registry.checked == [{conversation.device_id}] * 2
    if rooms is not None:
        assert rooms.closed == [str(conversation.id)] * 2


@pytest.mark.parametrize("limit", [1, 1000])
async def test_the_orphans_end_error_as_what_went_says(cloud, store, limit) -> None:
    """A conversation on a device that its home no longer holds, and one past opening_time in
    a room that LiveKit closed, or never opened, end error; one in an open room lasts, and so
    does one younger than opening_time, whose room its opening may not have made yet, though
    its device's home holds it no longer. ``limit`` at a time, all of them."""
    rooms, registry = Rooms(), Registry()
    sweeps = sweeping(cloud, store, registry, rooms)
    before = opened_before(cloud)
    removed = await added(store, create_time=before)
    closed = await added(store, create_time=before)
    in_room = await added(store, create_time=before)
    opening = await added(store, create_time=opened_before(cloud, -10))
    registry.devices = {closed.device_id, in_room.device_id, opening.device_id}
    rooms.opened = [str(in_room.id)]
    written = await ends_written(cloud)
    assert await sweeps.orphans(limit) == 2
    assert await sweeps.orphans(limit) == 0
    assert await why(cloud, removed) == "error"
    assert await why(cloud, closed) == "error"
    assert await why(cloud, in_room) is None
    assert await why(cloud, opening) is None
    # Each end goes with its event, which has its device's session send it.
    assert sorted((await ends_written(cloud))[len(written) :]) == sorted(
        [str(removed.id), str(closed.id)]
    )


async def test_a_young_conversation_on_a_removed_device_ends(cloud, store) -> None:
    """opening_time is for the room: a device that its home no longer holds is in no
    conversation, however young."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, Rooms())
    young = await added(store)
    assert await sweeps.orphans(1000) == 1
    assert await why(cloud, young) == "error"


async def test_with_no_server_every_conversation_ends_error(cloud, store) -> None:
    """No agent can be in a room that no server holds, however young."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, None)
    old, young = await added(store, create_time=opened_before(cloud)), await added(store)
    registry.devices = {old.device_id, young.device_id}
    assert await sweeps.orphans(1) == 2
    assert await why(cloud, old) == "error"
    assert await why(cloud, young) == "error"


@pytest.mark.parametrize("lock", ["FOR NO KEY UPDATE", "FOR KEY SHARE"])
async def test_the_orphans_skip_what_another_transaction_holds(cloud, store, lock) -> None:
    """A conversation that another transaction holds, as an end's UPDATE does, or with the
    weakest lock that the sweep's own conflicts with, is left to a later pass, without a
    wait: the others end (docs/decisions/0016-sweeps.md)."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    held, free = await added(store), await added(store)
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text(f"SELECT 1 FROM conversation.conversations WHERE id = :id {lock}"),
                {"id": held.id},
            )
            assert await asyncio.wait_for(sweeps.orphans(1000), 5) == 1
            await holder.rollback()
    finally:
        await engine.dispose()
    assert await why(cloud, held) is None
    assert await why(cloud, free) == "error"
    assert await sweeps.orphans(1000) == 1
    assert await why(cloud, held) == "error"


async def aged(cloud: Cloud, conversation: Conversation, end_time: datetime) -> None:
    await cloud.sql(
        "UPDATE conversation.conversations SET end_time = :end_time WHERE id = :id",
        end_time=end_time,
        id=conversation.id,
    )


async def test_the_ended_conversations_go_past_ended_retention(cloud, store) -> None:
    """Counted from their end, the oldest first, a batch at a time: one a minute short of it
    stays, and so does one under way."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    old, older, recent, live = [await added(store) for _ in range(4)]
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        for conversation in (old, older, recent):
            assert await transaction.end(conversation.id, "idle", moment)
    past = moment - timedelta(seconds=cloud.settings.conversation.ended_retention)
    await aged(cloud, old, past - timedelta(seconds=1))
    await aged(cloud, older, past - timedelta(days=1))
    await aged(cloud, recent, past + timedelta(minutes=1))
    assert await sweeps.ended(1) == 1
    assert await why(cloud, older) == "gone"
    assert await why(cloud, old) == "idle"
    assert await sweeps.ended(1000) == 1
    assert await sweeps.ended(1000) == 0
    assert [await why(cloud, each) for each in (old, recent, live)] == ["gone", "idle", None]


@pytest.mark.parametrize("lock", ["FOR UPDATE", "FOR KEY SHARE"])
async def test_the_ended_sweep_skips_what_another_transaction_holds(cloud, store, lock) -> None:
    """A conversation that a deletion holds, or another transaction with the weakest lock that
    the sweep's own conflicts with, is left to a later pass, without a wait
    (docs/decisions/0016-sweeps.md)."""
    sweeps = sweeping(cloud, store, Registry(), Rooms())
    held, free = await added(store), await added(store)
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        for conversation in (held, free):
            assert await transaction.end(conversation.id, EndReason.USER, moment)
    past = moment - timedelta(seconds=cloud.settings.conversation.ended_retention)
    for conversation in (held, free):
        await aged(cloud, conversation, past - timedelta(seconds=1))
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text(f"SELECT 1 FROM conversation.conversations WHERE id = :id {lock}"),
                {"id": held.id},
            )
            assert await asyncio.wait_for(sweeps.ended(1000), 5) == 1
            await holder.rollback()
    finally:
        await engine.dispose()
    assert (await why(cloud, held), await why(cloud, free)) == ("user", "gone")
    assert await sweeps.ended(1000) == 1
    assert await why(cloud, held) == "gone"


async def test_an_end_is_kept_once_and_only_for_its_device(cloud, store) -> None:
    """The first end wins, with its event; another device's session ends nothing of it."""
    conversation = await added(store)
    moment = datetime.now(UTC)
    written = await ends_written(cloud)
    async with store.transaction() as transaction:
        assert not await transaction.end(
            conversation.id, EndReason.USER, moment, device_id=uuid.uuid7()
        )
        assert await transaction.end(
            conversation.id, "idle", moment, device_id=conversation.device_id
        )
        assert not await transaction.end(conversation.id, EndReason.USER, moment)
    assert await why(cloud, conversation) == "idle"
    assert (await ends_written(cloud))[len(written) :] == [str(conversation.id)]


async def test_a_device_is_in_one_conversation_at_most(cloud, store) -> None:
    """A device's new one takes the place of the one that it was in, which ends with its
    event; an identifier that is taken, or a second unended one, is not kept."""
    first = await added(store)
    elsewhere = await added(store)
    written = await ends_written(cloud)
    moment = datetime.now(UTC)
    async with store.transaction() as transaction:
        assert await transaction.end_current(first.device_id, EndReason.ERROR, moment) == 1
        assert await transaction.end_current(first.device_id, EndReason.ERROR, moment) == 0
    assert await why(cloud, first) == "error"
    assert await why(cloud, elsewhere) is None
    assert (await ends_written(cloud))[len(written) :] == [str(first.id)]
    second = await added(store, first.device_id)
    async with store.transaction() as transaction:
        assert await transaction.current(first.device_id) == second
        assert not await transaction.add(second)
        assert not await transaction.add(dataclasses.replace(second, id=uuid.uuid7()))
        # The transaction goes on after either.
        assert await transaction.current(first.device_id) == second


async def test_the_ends_of_more_conversations_than_a_statement_takes_parameters(store) -> None:
    """A session's check asks for the ends of what it holds, in one statement whatever their
    number: past asyncpg's 32,767 parameters too."""
    conversation = await added(store)
    many = [uuid.uuid7() for _ in range(40_000)] + [conversation.id]
    async with store.transaction() as transaction:
        assert await transaction.ends(many) == {conversation.id: None}
        assert await transaction.ends([]) == {}

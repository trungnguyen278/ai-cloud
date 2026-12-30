# SPDX-License-Identifier: MIT
"""What the worker does for the conversations (docs/decisions/0016-sweeps.md,
docs/decisions/0031-conversations.md): each end has the device's session checked and closes
the room once the device left it; the sweeps end the conversations that nothing holds any
more, or forget them with their device, and forget those past their time, and nothing else;
and the store's own steps that no request shows."""

import asyncio
import contextlib
import dataclasses
import uuid
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app_api import Cloud
from conversation_rows import REGISTERED, added, ends_written, why
from events_module import until
from rooms import Rooms
from sqlalchemy import text

from ai_cloud.conversation.adapters.postgres import BriefStore, PostgresStore
from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.service import Closings, Sweeps
from ai_cloud.devices.api import EndReason
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio


@dataclass
class Registry:
    """The devices that their homes hold, each with its registration, and the checks asked of
    their sessions."""

    devices: dict[UUID, datetime] = field(default_factory=dict)
    checked: list[set[UUID]] = field(default_factory=list)

    async def registered(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        return {each: self.devices[each] for each in device_ids if each in self.devices}

    def hold(self, *conversations: Conversation) -> None:
        """Have the homes of ``conversations`` hold their devices, as they asked."""
        self.devices |= {each.device_id: each.registered for each in conversations}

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


def end_of(conversation_id: UUID, device_id: UUID) -> Event:
    ended = ConversationEnded(conversation_id, device_id)
    return Event(
        uuid.uuid7(),
        "/conversation",
        ConversationEnded.TYPE,
        ended.subject,
        datetime.now(UTC),
        ended.data(),
    )


@pytest.mark.parametrize("served", [True, False], ids=["rooms", "no server"])
async def test_an_end_checks_the_device_and_closes_its_room(make_settings, served) -> None:
    """Each may run twice, to the same effect, and neither waits for the other."""
    rooms = Rooms() if served else None
    registry = Registry()
    closings = Closings(make_settings().conversation, rooms, registry)
    conversation, device = uuid.uuid7(), uuid.uuid7()
    for _ in range(2):
        await closings.check_session(end_of(conversation, device))
    assert registry.checked == [{device}] * 2
    if rooms is not None:
        assert rooms.closed == []
    for _ in range(2):
        await closings.close_room(end_of(conversation, device))
    assert registry.checked == [{device}] * 2
    if rooms is not None:
        assert rooms.closed == [str(conversation)] * 2


@pytest.mark.parametrize("leaves", [True, False])
async def test_a_room_closes_once_its_device_left_it(make_settings, leaves) -> None:
    """A device whose room closes before the end came to it, on its control channel, takes its
    media for lost: the cloud waits for it to leave, leave_timeout at most, for it may never
    hear of it. The agent, which stays, holds nothing up."""
    settings = make_settings(conversation={"leave_timeout": 1, "leave_poll_interval": 0.05})
    conversation, device_id = uuid.uuid7(), uuid.uuid7()
    room, device = str(conversation), f"device-{device_id}"
    rooms = Rooms(opened=[room], present={(room, device), (room, "agent")})
    closings = Closings(settings.conversation, rooms, Registry())
    clock = asyncio.get_running_loop().time
    started = clock()
    closing = asyncio.create_task(closings.close_room(end_of(conversation, device_id)))
    await asyncio.sleep(0.2)
    assert rooms.closed == []
    if leaves:
        rooms.present.discard((room, device))
    await asyncio.wait_for(closing, 5)
    assert rooms.closed == [room]
    assert (clock() - started < 0.9) is leaves


@pytest.mark.parametrize("limit", [1, 1000])
async def test_the_orphans_end_error_as_what_went_says(cloud, store, limit) -> None:
    """One past opening_time in a room that LiveKit closed, or never opened, ends error; one
    in an open room lasts, and so does one younger than opening_time, whose room its opening
    may not have made yet. One on a device that its home no longer holds goes, with its end's
    event. ``limit`` at a time, all of them."""
    rooms, registry = Rooms(), Registry()
    sweeps = sweeping(cloud, store, registry, rooms)
    before = opened_before(cloud)
    removed = await added(store, create_time=before)
    closed = await added(store, create_time=before)
    in_room = await added(store, create_time=before)
    opening = await added(store, create_time=opened_before(cloud, -10))
    registry.hold(closed, in_room, opening)
    rooms.opened = [str(in_room.id)]
    written = await ends_written(cloud)
    assert await sweeps.orphans(limit) == 2
    assert await sweeps.orphans(limit) == 0
    assert await why(cloud, removed) == "gone"
    assert await why(cloud, closed) == "error"
    assert await why(cloud, in_room) is None
    assert await why(cloud, opening) is None
    # Each end goes with its event, which has its device's session send it.
    assert sorted((await ends_written(cloud))[len(written) :]) == sorted(
        [str(removed.id), str(closed.id)]
    )


async def test_a_removed_device_s_registration_is_forgotten_whole(cloud, store) -> None:
    """An opening cut between keeping its conversation and checking its device left one that no
    removal sees again: it goes, however young, and in an open room, with what else the cloud
    keeps of that registration (the cloud link, leave). What the device's new registration
    keeps stays, and so does another device's."""
    registry, rooms = Registry(), Rooms()
    sweeps = sweeping(cloud, store, registry, rooms)
    since = await added(store, registered=REGISTERED + timedelta(hours=1))
    async with store.transaction() as transaction:
        assert await transaction.end(since.id, "idle", datetime.now(UTC))
    over = await added(store, since.device_id)
    async with store.transaction() as transaction:
        assert await transaction.end(over.id, "idle", datetime.now(UTC))
    young, other = await added(store, since.device_id), await added(store)
    rooms.opened = [str(young.id), str(other.id)]
    registry.hold(since, other)
    written = await ends_written(cloud)
    assert await sweeps.orphans(1000) == 1
    kept = [await why(cloud, each) for each in (young, over, since, other)]
    assert kept == ["gone", "gone", "idle", None]
    assert (await ends_written(cloud))[len(written) :] == [str(young.id)]


async def test_with_no_server_every_conversation_ends_error(cloud, store) -> None:
    """No agent can be in a room that no server holds, however young."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, None)
    old, young = await added(store, create_time=opened_before(cloud)), await added(store)
    registry.hold(old, young)
    assert await sweeps.orphans(1) == 2
    assert await why(cloud, old) == "error"
    assert await why(cloud, young) == "error"


@pytest.mark.parametrize("registered", [True, False], ids=["ends", "goes"])
@pytest.mark.parametrize("lock", ["FOR NO KEY UPDATE", "FOR KEY SHARE"])
async def test_the_orphans_skip_what_another_transaction_holds(
    cloud, store, lock, registered
) -> None:
    """A conversation that another transaction holds, as an end's UPDATE does, or with the
    weakest lock that the sweep's own conflicts with, is left to a later pass, without a
    wait: the others end, or go (docs/decisions/0016-sweeps.md)."""
    registry = Registry()
    sweeps = sweeping(cloud, store, registry, Rooms())
    before = opened_before(cloud)
    held, free = [await added(store, create_time=before) for _ in range(2)]
    if registered:
        registry.hold(held, free)
    settled = "error" if registered else "gone"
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
    assert await why(cloud, free) == settled
    assert await sweeps.orphans(1000) == 1
    assert await why(cloud, held) == settled


async def test_a_removed_device_s_conversation_let_go_meanwhile_waits_to_be_forgotten(
    cloud, store
) -> None:
    """Another transaction held it as the sweep forgot what it could of its registration, and
    no longer holds it as the sweep ends the others: ended ``error``, it would stay for
    ended_retention."""
    held = await added(store, create_time=opened_before(cloud))
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text("SELECT 1 FROM conversation.conversations WHERE id = :id FOR UPDATE"),
                {"id": held.id},
            )

            class Letting(Rooms):
                async def open_rooms(self, rooms: Collection[str]) -> set[str]:
                    await holder.rollback()
                    return await super().open_rooms(rooms)

            assert await sweeping(cloud, store, Registry(), Letting()).orphans(1000) == 0
            assert not holder.in_transaction()
    finally:
        await engine.dispose()
    assert await why(cloud, held) is None
    assert await sweeping(cloud, store, Registry(), Rooms()).orphans(1000) == 1
    assert await why(cloud, held) == "gone"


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


async def test_a_conversation_is_read_whether_or_not_it_ended(cloud, store) -> None:
    conversation = await added(store)
    async with store.transaction() as transaction:
        assert await transaction.conversation(conversation.id) == conversation
        assert await transaction.conversation(uuid.uuid7()) is None
        assert await transaction.end(conversation.id, "idle", conversation.create_time)
        ended = await transaction.conversation(conversation.id)
    assert ended == dataclasses.replace(
        conversation, end_time=conversation.create_time, end_reason="idle"
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_the_agent_s_store_keeps_no_connection_between_its_uses(cloud, fails) -> None:
    """Each conversation's agent is a process of its own, and there may be many: one that held
    a connection for as long as its person talks would leave none to the api
    (docs/decisions/0032-the-agent-process.md, decision 6)."""
    name = f"ai-cloud tests, {uuid.uuid4()}"

    async def connections() -> int:
        [[count]] = await cloud.sql(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name", name=name
        )
        return count

    engine = create_engine(cloud.database, cloud.settings.database, name)
    store = BriefStore(engine)
    try:
        for _ in range(2):
            with pytest.raises(KeyError) if fails else contextlib.nullcontext():
                async with store.transaction() as transaction:
                    assert await transaction.conversation(uuid.uuid7()) is None
                    assert await connections() == 1
                    if fails:
                        raise KeyError

            async def none() -> bool:
                return await connections() == 0

            await until(none)
        conversation = await added(store)
        assert await why(cloud, conversation) is None
    finally:
        await engine.dispose()


async def test_the_agent_s_store_makes_one_transaction_at_a_time(cloud) -> None:
    """A turn is counted as its conversation ends: the end of either would let go of the other's
    connection, too."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    store = BriefStore(engine)
    under_way = 0

    async def use() -> None:
        nonlocal under_way
        async with store.transaction() as transaction:
            under_way += 1
            assert under_way == 1
            await transaction.conversation(uuid.uuid7())
            under_way -= 1

    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(use() for _ in range(5)))
    finally:
        await engine.dispose()

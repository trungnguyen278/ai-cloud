# SPDX-License-Identifier: MIT
"""The conversations that the devices ask for, as a robot asks on the cloud link and the cloud
opens them with rooms kept in memory (tests/rooms.py; the cloud link, Conversations, Opening
one; docs/decisions/0031-conversations.md): each answer, each end, what goes with a home, and
what the worker does with each end."""

import asyncio
import dataclasses
import logging
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import redis.asyncio
from app_api import Cloud, Family, bearer
from conversation_rows import REGISTERED, added, ends_written, why, zone_of_another_day
from device import Device
from drop_in_rows import added as added_drop_in
from events_module import EVENTS, until
from link import Link, linked, served, token
from rooms import KEYS as LIVEKIT_KEYS
from rooms import URL, Rooms
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.domain.budget import Kind, Line
from ai_cloud.conversation.ports import Registrations as RegistrationsPort
from ai_cloud.conversation.service import Conversations, Forgetting, budget_of
from ai_cloud.devices.api import (
    Code,
    DeviceRemoved,
    EndReason,
    Opened,
    Refused,
    Registrations,
    Registry,
    Requested,
    consumers,
)
from ai_cloud.drop_ins.adapters.postgres import PostgresStore as DropInStore
from ai_cloud.entry import worker
from ai_cloud.entry.worker import WorkerSecrets, serve
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio

# Short times, so that what waits for them is quick: each session is checked five times a
# second.
QUICK = {
    "devices": {"link": {"check_interval": 0.2, "presence_ttl": 2, "close_timeout": 1}},
}
FORGOTTEN = "a deleted home's conversations are forgotten"
REMOVED = "a removed device's conversations are forgotten"
LEFT = "an opening's device left its home: its conversations are forgotten"
NO_ROOM = "a conversation was refused: the day's budget has no room for it"

# A day that has room for two conversations.
BUDGET = {"budget": {"daily": 0.2, "hold": 0.1, "zone": zone_of_another_day()}}


@pytest.fixture
async def engine(cloud: Cloud) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def store(engine: AsyncEngine) -> PostgresStore:
    return PostgresStore(engine)


async def ready(make_cloud: Any, **changes: Any) -> tuple[Cloud, Family, Device]:
    """A cloud with ``changes`` to QUICK, a family, and a robot in its home."""
    cloud = await make_cloud(**(QUICK | changes))
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    return cloud, family, device


def request(conversation: UUID, seq: int = 1) -> dict[str, Any]:
    """A robot's conversation.request, as the cloud link's example has it."""
    return {
        "type": "conversation.request",
        "seq": seq,
        "conversation": str(conversation),
        "trigger": "wake_word",
        "context": {"battery": 82.0, "charging": False},
    }


async def refused(link: Link, reply_to: int) -> None:
    """The device hears that the cloud cannot open the conversation now, with no time to ask
    again."""
    heard = await link.hear()
    assert heard["type"] == "error", heard
    assert (heard["reply_to"], heard["code"]) == (reply_to, "unavailable")
    assert "retry_after" not in heard


async def kept(cloud: Cloud) -> int:
    [[count]] = await cloud.sql("SELECT count(*) FROM conversation.conversations")
    return count


def deleted(home_id: UUID) -> Event:
    """The accounts' event of ``home_id``'s deletion, as the worker hands it to a consumer."""
    data = {"home_id": str(home_id)}
    return Event(uuid.uuid7(), "/accounts", HomeDeleted.TYPE, str(home_id), datetime.now(UTC), data)


async def removals(cloud: Cloud) -> list[Event]:
    """The devices' events of their removals, as the worker hands them to a consumer."""
    rows = await cloud.sql(
        "SELECT * FROM devices.outbox WHERE type = :type ORDER BY seq", type=DeviceRemoved.TYPE
    )
    return [
        Event(row.id, "/devices", row.type, row.subject, row.create_time, row.data) for row in rows
    ]


async def devices_forget(cloud: Cloud, engine: AsyncEngine, home_id: UUID) -> None:
    """Hand the devices' consumer the event of ``home_id``'s deletion, as the worker would."""
    client = redis.asyncio.Redis.from_url(cloud.redis_url)
    try:
        [handler] = [
            each.handlers[HomeDeleted.TYPE]
            for each in consumers(cloud.settings.devices, engine, client)
            if HomeDeleted.TYPE in each.handlers
        ]
        await handler(deleted(home_id))
    finally:
        await client.aclose()


def requested_by(device_id: UUID, home_id: UUID, registered: datetime = REGISTERED) -> Requested:
    """A request for a new conversation, by ``device_id`` in ``home_id`` under the registration
    ``registered``."""
    return Requested(
        conversation=uuid.uuid7(),
        device_id=device_id,
        home_id=home_id,
        registered=registered,
        trigger="touch",
        battery=None,
        charging=None,
        time_zone="Europe/Paris",
        languages=("fr",),
    )


def opening(
    cloud: Cloud, store: PostgresStore, registrations: RegistrationsPort, rooms: Rooms
) -> Conversations:
    """The conversations of ``store``, as the cloud's settings open them."""
    settings = cloud.settings.conversation
    return Conversations(
        store,
        registrations,
        rooms,
        agent=settings.agent_name,
        budget=budget_of(settings),
        open_timeout=settings.open_timeout,
    )


class Registered:
    """The devices' registrations, as a test says them: whether each holds, and each check."""

    def __init__(self, holding: bool = True) -> None:
        self.holding = holding
        self.checked: list[tuple[UUID, datetime]] = []

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        self.checked.append((device_id, registered))
        return self.holding


class Unanswering(Registered):
    """Registrations that answer no opening's check, and then hold the device or not."""

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        holding = await super().holds(device_id, registered)
        if len(self.checked) == 1:
            await asyncio.Event().wait()
        return holding


class Failing(Registered):
    """Registrations whose first check PostgreSQL does not answer in time, as asyncpg says."""

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        holding = await super().holds(device_id, registered)
        if len(self.checked) == 1:
            raise TimeoutError
        return holding


class Leaving:
    """Registrations that hold the device as its opening checks, then wait at the next check
    until the test says whether the device left its home."""

    def __init__(self) -> None:
        self.checks = 0
        self.asked = asyncio.Event()
        self.left: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    async def holds(self, device_id: UUID, registered: datetime) -> bool:
        self.checks += 1
        if self.checks == 1:
            return True
        self.asked.set()
        return not await self.left


@dataclass
class Waiting(Rooms):
    """Rooms whose opening waits for ever, and says that it began."""

    began: asyncio.Event = field(default_factory=asyncio.Event)

    async def open_room(self, room: str, *, agent: str | None = None) -> None:
        self.began.set()
        await asyncio.Event().wait()


# Opening one, and ending it.


async def test_a_device_opens_a_conversation_with_the_agent_and_ends_it(make_cloud) -> None:
    """The room that the cloud makes has the agent dispatched to it, and the device's token
    publishes data too; the conversation keeps what the request and the hello say."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    conversation = uuid.uuid7()
    room = str(conversation)
    identity = f"device-{device.id}"
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        assert (await link.open())["conversations"] is True
        await link.say(request(conversation))
        assert await link.hear() == {
            "type": "conversation.start",
            "seq": 1,
            "reply_to": 1,
            "conversation": room,
            "listen": True,
            "media": {"livekit": {"url": URL, "token": f"{room}.{identity}"}},
        }
        assert rooms.opened == [room]
        assert rooms.agents == {room: cloud.settings.conversation.agent_name}
        assert rooms.data == rooms.tokens == [(room, identity)]
        [row] = await cloud.sql(
            "SELECT * FROM conversation.conversations WHERE id = :id", id=conversation
        )
        assert (row.home_id, row.device_id) == (UUID(family.home["id"]), device.id)
        assert (row.trigger, row.battery, row.charging) == ("wake_word", 82.0, False)
        assert (row.time_zone, row.languages) == ("Asia/Ho_Chi_Minh", ["vi", "en"])
        assert row.end_time is None and row.end_reason is None
        await link.say(
            {"type": "conversation.end", "seq": 2, "conversation": room, "reason": "idle"}
        )

        async def ended() -> bool:
            return await why(cloud, conversation) == "idle"

        await until(ended)
    assert await ends_written(cloud) == [room]


@pytest.mark.parametrize("silent", [False, True], ids=["down", "silent"])
async def test_a_room_that_does_not_open_ends_its_conversation_error(
    make_cloud, silent, caplog
) -> None:
    """LiveKit cannot be reached, or does not answer within open_timeout: the device hears
    unavailable within its start_timeout, and the conversation ends."""
    rooms = Rooms(down=not silent, silent=silent)
    timeouts = {"open_timeout": 0.5, "opening_time": 1}
    cloud, _, device = await ready(make_cloud, rooms=rooms, conversation=timeouts)
    conversation = uuid.uuid7()
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(request(conversation))
        await refused(link, 1)

        async def ended() -> bool:
            # A device whose room is late is answered before the conversation ends.
            return await why(cloud, conversation) == "error"

        await until(ended)
    assert await ends_written(cloud) == [str(conversation)]
    assert rooms.opened == rooms.tokens == []
    said = "a conversation did not open in time" if silent else "a conversation's room did not open"
    [record] = [r for r in caplog.records if r.getMessage() == said]
    assert (record.conversation, record.device) == (str(conversation), str(device.id))


async def test_a_cloud_that_names_no_livekit_server_opens_no_conversation(make_cloud) -> None:
    cloud, _, device = await ready(make_cloud, livekit={"url": "", "api_url": ""})
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(request(uuid.uuid7()))
        await refused(link, 1)
    assert await kept(cloud) == 0


async def test_an_identifier_that_names_another_is_refused(make_cloud) -> None:
    """A Drop In's, whose room it names too, and one that the device already used."""
    rooms = Rooms()
    cloud, _, device = await ready(make_cloud, rooms=rooms)
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        drop_in = (await added_drop_in(DropInStore(engine), started=False)).id
    finally:
        await engine.dispose()
    used = uuid.uuid7()
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(request(drop_in))
        await refused(link, 1)
        await link.say(request(used, seq=2))
        assert (await link.hear())["type"] == "conversation.start"
        await link.say(
            {"type": "conversation.end", "seq": 3, "conversation": str(used), "reason": "idle"}
        )

        async def ended() -> bool:
            return await why(cloud, used) == "idle"

        await until(ended)
        await link.say(request(used, seq=4))
        await refused(link, 4)
    assert rooms.opened == [str(used)]
    assert await kept(cloud) == 1


async def test_an_opening_ends_the_conversation_that_its_device_was_in(cloud, store) -> None:
    """Whatever the session holds, such as one whose end the session's hello could not keep:
    a device is in one conversation at most. The new one keeps what its request says, each
    of the snapshot's values unknown here."""
    rooms = Rooms()
    device_id, home_id = uuid.uuid7(), uuid.uuid7()
    unended = await added(store, device_id, home_id=home_id)
    registrations = Registered()
    conversations = opening(cloud, store, registrations, rooms)
    requested = requested_by(device_id, home_id)
    room = str(requested.conversation)
    assert await conversations.open(requested) == Opened(URL, f"{room}.device-{device_id}")
    assert registrations.checked == [(device_id, REGISTERED)]
    assert await why(cloud, unended) == "error"
    assert await ends_written(cloud) == [str(unended.id)]
    [row] = await cloud.sql(
        "SELECT registered, trigger, battery, charging, time_zone, languages, end_reason"
        " FROM conversation.conversations WHERE id = :id",
        id=requested.conversation,
    )
    assert tuple(row) == (REGISTERED, "touch", None, None, "Europe/Paris", ["fr"], None)


async def test_an_opening_whose_device_left_its_home_keeps_nothing_of_its_registration(
    cloud, store, caplog
) -> None:
    """The device was removed after its session read its registration, before its
    conversation was kept or as it was, so that what forgot the registration's conversations
    did not see this one: the opening forgets them, ending each under way with an end's
    event, and the device hears ``unavailable``. A registration of the device that came since
    keeps its own (PRIV-4)."""
    rooms = Rooms()
    device_id, home_id = uuid.uuid7(), uuid.uuid7()
    since = await added(store, device_id, registered=REGISTERED + timedelta(hours=1))
    async with store.transaction() as transaction:
        assert await transaction.end(since.id, "idle", datetime.now(UTC))
    unended = await added(store, device_id, home_id=home_id)
    requested = requested_by(device_id, home_id)
    conversations = opening(cloud, store, Registered(False), rooms)
    assert await conversations.open(requested) == Refused(Code.UNAVAILABLE)
    gone = [await why(cloud, each) for each in (unended, requested.conversation, since)]
    assert gone == ["gone", "gone", "idle"]
    written = [str(each) for each in (since.id, unended.id, requested.conversation)]
    assert await ends_written(cloud) == written
    assert rooms.opened == rooms.tokens == []
    [said] = [r for r in caplog.records if r.getMessage() == LEFT]
    assert (said.conversation, said.device) == (str(requested.conversation), str(device_id))


@pytest.mark.parametrize("left", [False, True], ids=["in its home", "removed"])
async def test_an_opening_cancelled_as_its_room_opens_leaves_no_conversation_under_way(
    cloud, store, left
) -> None:
    """As when its session ends, and its handling is cancelled once, then again as it stops
    waiting for it: the conversation ends ``error``, or goes if its device left its home
    meanwhile, and none waits for an opening that will not come."""
    rooms = Waiting()
    registrations = Leaving()
    conversations = opening(cloud, store, registrations, rooms)
    requested = requested_by(uuid.uuid7(), uuid.uuid7())
    asking = asyncio.create_task(conversations.open(requested))
    await asyncio.wait_for(rooms.began.wait(), 5)
    asking.cancel()
    await asyncio.wait_for(registrations.asked.wait(), 5)
    # It lasts until that end is kept, since what stops the replica closes the store after it.
    assert not asking.done()
    asking.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asking
    registrations.left.set_result(left)

    async def settled() -> bool:
        return await why(cloud, requested.conversation) == ("gone" if left else "error")

    await until(settled)
    assert await ends_written(cloud) == [str(requested.conversation)]
    assert rooms.opened == rooms.tokens == []


@pytest.mark.parametrize("holding", [True, False], ids=["in its home", "removed"])
async def test_an_opening_takes_open_timeout_at_most_wherever_it_waits(
    make_cloud, store, caplog, holding
) -> None:
    """Not LiveKit's call alone: here, its device's registration is not read in time. The
    device hears of it before its start_timeout, and the conversation, kept already, ends
    error, or goes if its device left its home."""
    cloud = await make_cloud(conversation={"open_timeout": 0.3})
    rooms = Rooms()
    conversations = opening(cloud, store, Unanswering(holding), rooms)
    requested = requested_by(uuid.uuid7(), uuid.uuid7())
    refusal = await asyncio.wait_for(conversations.open(requested), 5)
    assert refusal == Refused(Code.UNAVAILABLE)

    async def settled() -> bool:
        return await why(cloud, requested.conversation) == ("error" if holding else "gone")

    await until(settled)
    assert await ends_written(cloud) == [str(requested.conversation)]
    assert rooms.opened == rooms.tokens == []
    [said] = [r for r in caplog.records if r.getMessage() == "a conversation did not open in time"]
    assert said.conversation == str(requested.conversation)


@pytest.mark.parametrize("store_fails", [False, True], ids=["hangs", "fails"])
async def test_a_late_opening_is_answered_though_it_cannot_be_ended(
    caplog: pytest.LogCaptureFixture, make_settings: Any, store_fails: bool
) -> None:
    """The device gives up on its own soon after open_timeout: the answer does not wait for what
    was too slow already. The orphans sweep ends what is left."""

    class Slow:
        begun = 0

        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            self.begun += 1
            if self.begun > 1 and store_fails:
                raise ConnectionError("the database is down")
            await asyncio.Event().wait()
            yield

    store = Slow()
    conversations = Conversations(
        store,  # type: ignore[arg-type]
        Registered(),
        Rooms(),
        agent="conversation",
        budget=budget_of(make_settings().conversation),
        open_timeout=0.05,
    )
    requested = requested_by(uuid.uuid7(), uuid.uuid7())
    refusal = await asyncio.wait_for(conversations.open(requested), 5)
    assert refusal == Refused(Code.UNAVAILABLE)
    async with asyncio.timeout(5):
        while store.begun < 2 or (store_fails and conversations._forsaking):
            await asyncio.sleep(0)
    said = [each.getMessage() for each in caplog.records if each.levelno >= logging.WARNING]
    assert said == ["a conversation did not open in time"] + (
        ["a conversation that did not open was not ended"] if store_fails else []
    )


async def test_a_store_that_fails_in_time_is_the_caller_s(cloud, store, caplog) -> None:
    """Its own timeout is not open_timeout: the caller answers as it does for the store
    (docs/decisions/0029-a-database-that-cannot-serve.md). The conversation, kept already, ends."""
    conversations = opening(cloud, store, Failing(), Rooms())
    requested = requested_by(uuid.uuid7(), uuid.uuid7())
    with pytest.raises(TimeoutError):
        await conversations.open(requested)
    assert await why(cloud, requested.conversation) == "error"
    assert "did not open in time" not in caplog.text


async def test_an_opening_that_is_not_kept_in_time_keeps_nothing(make_cloud, store, engine) -> None:
    """Another transaction holds the conversation that its device was in, for longer than
    open_timeout."""
    cloud = await make_cloud(conversation={"open_timeout": 0.3})
    before = await added(store)
    conversations = opening(cloud, store, Registered(), Rooms())
    requested = requested_by(before.device_id, before.home_id)
    async with engine.connect() as holder:
        await holder.begin()
        await holder.execute(
            text("SELECT 1 FROM conversation.conversations WHERE id = :id FOR UPDATE"),
            {"id": before.id},
        )
        refusal = await asyncio.wait_for(conversations.open(requested), 5)
        await holder.rollback()
    assert refusal == Refused(Code.UNAVAILABLE)

    async def settled() -> bool:
        # The device is answered first: what follows may yet end something.
        return not conversations._forsaking

    await until(settled)
    assert await why(cloud, requested.conversation) == "gone"
    assert await why(cloud, before) is None
    assert await ends_written(cloud) == []


async def test_an_opening_cut_ends_no_other_device_s_conversation_of_its_identifier(
    cloud, store
) -> None:
    """The identifier is the device's to choose, and another's may have it."""
    theirs = await added(store)
    asked = requested_by(uuid.uuid7(), uuid.uuid7())
    requested = dataclasses.replace(asked, conversation=theirs.id)

    class Failing(PostgresStore):
        """A store that fails as it keeps the opening's conversation."""

        failed = False

        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[Any]:
            if not self.failed:
                self.failed = True
                raise ConnectionError("the database is down")
            async with super().transaction() as transaction:
                yield transaction

    conversations = opening(cloud, Failing(store._engine), Registered(), Rooms())
    with pytest.raises(ConnectionError):
        await conversations.open(requested)
    assert await why(cloud, theirs) is None


# The orders in which the opening, the conversations' consumer of the home's deletion and the
# devices' come.
ORDERS = [
    ("conversations", "opening", "devices"),
    ("conversations", "devices", "opening"),
    ("devices", "opening", "conversations"),
]


@pytest.mark.parametrize("order", ORDERS, ids=["-".join(each) for each in ORDERS])
async def test_a_conversation_opened_as_its_home_goes_goes_with_it(
    cloud, engine, store, order, caplog
) -> None:
    """The worker hands the home's deletion to the conversations and to the devices in no
    order, and a session stands until the devices revoke it: whichever of the three comes
    when, nothing of the conversation stays (PRIV-4). The devices' removal of the home's
    devices reaches the conversations as its own event."""
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    home_id = UUID(family.home["id"])
    [[registered]] = await cloud.sql(
        "SELECT create_time FROM devices.devices WHERE id = :id", id=device.id
    )
    forgetting = Forgetting(store)
    conversations = opening(cloud, store, Registrations(engine), Rooms())
    requested = requested_by(device.id, home_id, registered)
    answer: Opened | Refused | None = None
    for step in order:
        if step == "conversations":
            await forgetting.home_deleted(deleted(home_id))
        elif step == "devices":
            await devices_forget(cloud, engine, home_id)
            for removal in await removals(cloud):
                await forgetting.device_removed(removal)
        else:
            answer = await conversations.open(requested)
    if order.index("opening") < order.index("devices"):
        assert isinstance(answer, Opened)
    else:
        assert answer == Refused(Code.UNAVAILABLE)
    assert await why(cloud, requested.conversation) == "gone"
    assert await kept(cloud) == 0
    assert await ends_written(cloud) == [str(requested.conversation)]
    # Said only of what the removal's event found.
    said = [
        (r.device, r.conversations, r.ended) for r in caplog.records if r.getMessage() == REMOVED
    ]
    assert said == ([(str(device.id), 1, 1)] if order == ORDERS[0] else [])


async def test_an_opening_under_a_registration_since_replaced_keeps_nothing(
    cloud, engine, store
) -> None:
    """The device was removed, then set up again, as its older session asked: the new
    registration is another, which keeps nothing of the older's, and the conversation goes
    with the older (PRIV-4)."""
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    [[older]] = await cloud.sql(
        "SELECT create_time FROM devices.devices WHERE id = :id", id=device.id
    )
    removed = await cloud.http.delete(
        f"{family.path}/devices/{device.id}", headers=bearer(family.owner)
    )
    assert removed.status_code == 204
    await cloud.add_device(family.owner, family.home, device)
    conversations = opening(cloud, store, Registrations(engine), Rooms())
    requested = requested_by(device.id, UUID(family.home["id"]), older)
    assert await conversations.open(requested) == Refused(Code.UNAVAILABLE)
    assert await why(cloud, requested.conversation) == "gone"
    assert await kept(cloud) == 0


# The day's budget (docs/decisions/0034-metering-and-the-daily-budget.md).


async def spend(cloud: Cloud, store: PostgresStore, dollars: str) -> None:
    """Have the conversations of today take ``dollars`` of the budget."""
    use = Line("google", "gemini-4-live", Kind.INPUT_AUDIO, 1, Decimal(dollars))
    async with store.transaction() as transaction:
        day = budget_of(cloud.settings.conversation).day(datetime.now(UTC))
        await transaction.record(day, [use])


async def test_a_day_that_is_spent_opens_no_conversation_until_the_next(
    make_cloud, store, caplog
) -> None:
    """The device hears why, and when it can ask again; the cloud keeps nothing of it, and tells
    the operator."""
    rooms = Rooms()
    cloud, _, device = await ready(make_cloud, rooms=rooms, conversation=BUDGET)
    await spend(cloud, store, "0.1000001")
    asked = datetime.now(UTC)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(request(uuid.uuid7()))
        heard = await link.hear()
    assert (heard["type"], heard["reply_to"], heard["code"]) == ("error", 1, "limit_reached")
    budget = budget_of(cloud.settings.conversation)
    again = asked + timedelta(seconds=heard["retry_after"])
    assert budget.day(again + timedelta(minutes=1)) == budget.day(asked) + timedelta(days=1)
    assert budget.day(again - timedelta(minutes=1)) == budget.day(asked)
    assert await kept(cloud) == 0
    assert rooms.opened == rooms.tokens == []
    [said] = [each for each in caplog.records if each.getMessage() == NO_ROOM]
    assert (said.device, said.spent, said.left) == (str(device.id), "0.1000", "0.1000")
    assert (said.daily, said.conversations) == ("0.2000", 0)


async def test_what_the_conversations_under_way_hold_is_free_as_they_end(make_cloud, store) -> None:
    """Those of every device, in every process: a device that finds no room is not told when
    there is some, which another's end may make at any time."""
    cloud = await make_cloud(conversation=BUDGET)
    conversations = opening(cloud, store, Registered(), Rooms())
    first, _ = await added(store), await added(store)
    requested = requested_by(uuid.uuid7(), uuid.uuid7())
    assert await conversations.open(requested) == Refused(Code.LIMIT_REACHED, None)
    assert await why(cloud, requested.conversation) == "gone"
    async with store.transaction() as transaction:
        assert await transaction.end(first.id, "idle", datetime.now(UTC))
    assert isinstance(await conversations.open(requested), Opened)


async def test_a_device_s_new_conversation_takes_the_room_of_its_last(make_cloud, store) -> None:
    """Which the opening ends, though the session never told of its end."""
    cloud = await make_cloud(conversation=BUDGET)
    conversations = opening(cloud, store, Registered(), Rooms())
    last, _ = await added(store), await added(store)
    requested = requested_by(last.device_id, last.home_id)
    assert isinstance(await conversations.open(requested), Opened)
    assert await why(cloud, last) == "error"


async def test_a_refused_conversation_ends_the_one_that_its_device_was_in(
    make_cloud, store
) -> None:
    """As every opening does: the device left it, as it asks for another."""
    cloud = await make_cloud(conversation=BUDGET)
    conversations = opening(cloud, store, Registered(), Rooms())
    last = await added(store)
    await spend(cloud, store, "0.2")
    refusal = await conversations.open(requested_by(last.device_id, last.home_id))
    assert isinstance(refusal, Refused) and refusal.code == Code.LIMIT_REACHED
    assert await why(cloud, last) == "error"
    assert await ends_written(cloud) == [str(last.id)]


async def test_openings_at_once_share_what_is_left_of_the_day(make_cloud, engine) -> None:
    """Of the replicas of the api too, which share nothing but the database: each sees the room
    that the others took."""
    cloud = await make_cloud(conversation=BUDGET)
    asked = [requested_by(uuid.uuid7(), uuid.uuid7()) for _ in range(6)]
    replicas = [opening(cloud, PostgresStore(engine), Registered(), Rooms()) for _ in asked]
    answers = await asyncio.gather(
        *(each.open(requested) for each, requested in zip(replicas, asked, strict=True))
    )
    assert [isinstance(each, Opened) for each in answers].count(True) == 2
    assert answers.count(Refused(Code.LIMIT_REACHED, None)) == 4
    assert await kept(cloud) == 2


async def test_a_request_in_a_conversation_ends_it_error(make_cloud) -> None:
    """The device left it, as it asks for one outside any; the cloud sends it no end."""
    rooms = Rooms()
    cloud, _, device = await ready(make_cloud, rooms=rooms)
    first, second = uuid.uuid7(), uuid.uuid7()
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(request(first))
        assert (await link.hear())["conversation"] == str(first)
        await link.say(request(second, seq=2))
        heard = await link.hear()
        assert (heard["type"], heard["conversation"]) == ("conversation.start", str(second))
        assert await why(cloud, first) == "error"
        assert await why(cloud, second) is None
    assert rooms.opened == [str(first), str(second)]
    assert await ends_written(cloud) == [str(first)]


@pytest.mark.parametrize("named", [False, True], ids=["asked", "named by a new hello"])
async def test_a_removed_device_ends_its_conversation_error_before_its_bye(
    make_cloud, named
) -> None:
    """Not not_allowed, which is a Drop In's (the cloud link 3.15, Ending): in the session
    that asked for it, or in a new one, whose hello names it, as after a lost connection."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    conversation = uuid.uuid7()
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            await link.say(request(conversation))
            assert (await link.hear())["type"] == "conversation.start"
            if not named:
                await removed_hears_its_end(cloud, family, device, link, conversation)
        if named:
            async with linked(url, await token(cloud, device)) as link:
                await link.open(conversation=str(conversation))
                await removed_hears_its_end(cloud, family, device, link, conversation)
    assert await why(cloud, conversation) == "error"


async def removed_hears_its_end(
    cloud: Cloud, family: Family, device: Device, link: Link, conversation: UUID
) -> None:
    """``device`` is removed from its home, and hears its conversation end ``error``, then its
    ``bye``."""
    removed = await cloud.http.delete(
        f"{family.path}/devices/{device.id}", headers=bearer(family.owner)
    )
    assert removed.status_code == 204
    heard = await link.hear()
    assert heard["type"] == "conversation.end", heard
    assert (heard["conversation"], heard["reason"]) == (str(conversation), "error")
    assert await link.hear() == {"type": "bye", "reason": "revoked"}


# What goes with a home, and what the worker does.


async def test_a_deleted_home_s_conversations_go_with_it(cloud, store, caplog) -> None:
    """Each, and each under way with an end's event, that closes its room. Another home's
    stay. Forgetting again what is gone does nothing, and says nothing."""
    home_id = uuid.uuid7()
    live = await added(store, home_id=home_id)
    over = await added(store, home_id=home_id)
    async with store.transaction() as transaction:
        assert await transaction.end(over.id, EndReason.ERROR, datetime.now(UTC))
    elsewhere = await added(store)
    written = await ends_written(cloud)
    forgetting = Forgetting(store)
    await forgetting.home_deleted(deleted(home_id))
    assert [await why(cloud, each) for each in (live, over)] == ["gone", "gone"]
    assert await why(cloud, elsewhere) is None
    assert (await ends_written(cloud))[len(written) :] == [str(live.id)]
    [said] = [r for r in caplog.records if r.getMessage() == FORGOTTEN]
    assert (said.home, said.conversations, said.ended) == (str(home_id), 2, 1)
    caplog.clear()
    written = await ends_written(cloud)
    await forgetting.home_deleted(deleted(home_id))
    assert await ends_written(cloud) == written
    assert not [r for r in caplog.records if r.getMessage() == FORGOTTEN]
    assert await why(cloud, elsewhere) is None


async def test_a_deleted_home_leaves_the_day_s_total_which_names_nothing_of_it(
    cloud, store
) -> None:
    """What its conversations took is spent all the same, and is the whole cloud's (PRIV-4)."""
    home_id = uuid.uuid7()
    await added(store, home_id=home_id)
    await spend(cloud, store, "0.5")
    await Forgetting(store).home_deleted(deleted(home_id))
    [row] = await cloud.sql("SELECT * FROM conversation.model_use")
    columns = {"day", "provider", "model", "kind", "estimated", "units", "cost"}
    assert set(row._mapping) == columns
    assert row.cost == Decimal("0.5")


async def test_the_worker_closes_each_ended_room_and_forgets_a_deleted_home(
    cloud, store, make_settings, monkeypatch
) -> None:
    """A conversation that its device ended has its room closed; one on a device that no home
    holds, the orphans sweep forgets at once, and its room is closed too; the other goes with
    its home. Each end has the device's session checked."""
    checked: set[UUID] = set()

    async def check(_registry: Registry, device_ids: Collection[UUID]) -> None:
        checked.update(device_ids)

    monkeypatch.setattr(Registry, "check", check)
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    home_id = UUID(home["id"])
    ended = await added(store, home_id=home_id)
    async with store.transaction() as transaction:
        assert await transaction.end(ended.id, "idle", datetime.now(UTC))
    orphan = await added(store, home_id=home_id)
    rooms = Rooms()
    monkeypatch.setattr(worker, "livekit_client", lambda *_: rooms)
    stop = asyncio.Event()
    secrets = WorkerSecrets(cloud.database, cloud.redis_url, LIVEKIT_KEYS)
    running = asyncio.create_task(serve(make_settings(events=EVENTS), secrets, stop))
    try:

        async def closed() -> bool:
            return set(rooms.closed) == {str(ended.id), str(orphan.id)} and checked == {
                ended.device_id,
                orphan.device_id,
            }

        await until(closed)
        assert await why(cloud, orphan) == "gone"
        response = await cloud.http.post(
            f"/app/v1/homes/{home['id']}:delete",
            json={"id_token": await cloud.id_token()},
            headers=bearer(tokens),
        )
        assert response.status_code == 204, response.text

        async def forgotten() -> bool:
            return await why(cloud, ended) == "gone"

        await until(forgotten)
    finally:
        stop.set()
        await asyncio.wait_for(running, 10)


async def test_the_worker_forgets_a_removed_device_s_conversations_at_once(
    cloud, store, make_settings, monkeypatch
) -> None:
    """Not after the retention of ended ones: removing a device deletes what the cloud keeps
    of it (the cloud link, leave), and closes its room. Another device's conversation in the
    home stays."""
    family = await cloud.family()
    removed, other = Device(), Device()
    for each in (removed, other):
        await cloud.add_device(family.owner, family.home, each)
    home_id = UUID(family.home["id"])
    registered = {
        row.id: row.create_time
        for row in await cloud.sql("SELECT id, create_time FROM devices.devices")
    }
    gone = await added(store, removed.id, home_id=home_id, registered=registered[removed.id])
    stays = await added(store, other.id, home_id=home_id, registered=registered[other.id])
    rooms = Rooms()
    monkeypatch.setattr(worker, "livekit_client", lambda *_: rooms)
    stop = asyncio.Event()
    secrets = WorkerSecrets(cloud.database, cloud.redis_url, LIVEKIT_KEYS)
    running = asyncio.create_task(serve(make_settings(events=EVENTS), secrets, stop))
    try:
        response = await cloud.http.delete(
            f"{family.path}/devices/{removed.id}", headers=bearer(family.owner)
        )
        assert response.status_code == 204, response.text

        async def forgotten() -> bool:
            return await why(cloud, gone) == "gone" and str(gone.id) in rooms.closed

        await until(forgotten)
        assert await why(cloud, stays) is None
        assert str(stays.id) not in rooms.closed
    finally:
        stop.set()
        await asyncio.wait_for(running, 10)

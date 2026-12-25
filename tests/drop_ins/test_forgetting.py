# SPDX-License-Identifier: MIT
"""What Drop In forgets as a home goes: all its Drop Ins, each record and each under way, which
goes with an end's event, "all go with the home" (the app API 1.17, Dropping in; PRIV-4;
docs/decisions/0021-livekit-rooms.md); a request in flight as its home goes, which keeps
nothing, nor one in flight as the session of the person's app ends; and the order in which
a statement that holds many Drop Ins holds them."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from app_api import Cloud, bearer
from drop_in_rows import added, ends_written, why
from events_module import EVENTS, until
from rooms import KEYS as LIVEKIT_KEYS
from rooms import Rooms
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.devices.api import ConversationStart, EndReason, Replied, Target
from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.api import DropIns
from ai_cloud.drop_ins.domain.errors import NotFound, Unauthenticated
from ai_cloud.drop_ins.domain.model import Person, Principal
from ai_cloud.drop_ins.service import DropInsService, Forgetting
from ai_cloud.entry.worker import WorkerSecrets, serve
from ai_cloud.shared.app_api import IdempotencyKey
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio

# The name in PostgreSQL of the connections that forget, so that a test sees them wait.
FORGETTING = "ai-cloud tests forgetting"
FORGOTTEN = "a deleted home's Drop Ins are forgotten"
# The person and the session of the Drop Ins whose locks a test sees.
MEMBER, SESSION = uuid.uuid7(), uuid.uuid7()


@pytest.fixture
async def engine(cloud: Cloud) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield engine
    finally:
        await engine.dispose()


def deleted(home_id: UUID) -> Event:
    """The accounts' event of ``home_id``'s deletion, as the worker hands it to a consumer."""
    data = {"home_id": str(home_id)}
    return Event(uuid.uuid7(), "/accounts", HomeDeleted.TYPE, str(home_id), datetime.now(UTC), data)


async def test_a_deleted_home_s_drop_ins_go_with_it(cloud, engine, caplog) -> None:
    """Each record, and each under way, or waiting for its device, which goes with an end's
    event, that closes its room and has its device's session end it. Another home's stay.
    Forgetting again what is gone does nothing, and says nothing."""
    store = PostgresStore(engine)
    home_id = uuid.uuid7()
    live = await added(store, home_id=home_id)
    pending = await added(store, home_id=home_id, started=False)
    record = await added(store, home_id=home_id)
    async with store.transaction() as transaction:
        assert await transaction.end(record.id, EndReason.USER, datetime.now(UTC))
    elsewhere = await added(store)
    written = await ends_written(cloud)
    forgetting = Forgetting(store)
    await forgetting.home_deleted(deleted(home_id))
    for drop_in in (live, pending, record):
        assert await why(cloud, drop_in) == "gone"
    assert await why(cloud, elsewhere) is None
    assert sorted((await ends_written(cloud))[len(written) :]) == sorted(
        [str(live.id), str(pending.id)]
    )
    [said] = [r for r in caplog.records if r.getMessage() == FORGOTTEN]
    assert (said.home, said.drop_ins, said.ended) == (str(home_id), 3, 2)
    caplog.clear()
    written = await ends_written(cloud)
    await forgetting.home_deleted(deleted(home_id))
    assert await ends_written(cloud) == written
    assert not [r for r in caplog.records if r.getMessage() == FORGOTTEN]
    assert await why(cloud, elsewhere) is None


async def test_the_worker_forgets_a_deleted_home_s_drop_ins(cloud, engine, make_settings) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    store = PostgresStore(engine)
    record = await added(store, home_id=uuid.UUID(home["id"]))
    async with store.transaction() as transaction:
        assert await transaction.end(record.id, EndReason.USER, datetime.now(UTC))
    stop = asyncio.Event()
    secrets = WorkerSecrets(cloud.database, cloud.redis_url, LIVEKIT_KEYS)
    settings = make_settings(events=EVENTS, livekit={"url": "", "api_url": ""})
    running = asyncio.create_task(serve(settings, secrets, stop))
    try:
        response = await cloud.http.post(
            f"/app/v1/homes/{home['id']}:delete",
            json={"id_token": await cloud.id_token()},
            headers=bearer(tokens),
        )
        assert response.status_code == 204, response.text

        async def forgotten() -> bool:
            return await why(cloud, record) == "gone"

        await until(forgotten)
    finally:
        stop.set()
        await asyncio.wait_for(running, 10)


# The order of the locks: a statement that holds many Drop Ins holds them in the order of
# their identifiers, so that two such statements never wait for each other.


async def waiting(engine: AsyncEngine) -> bool:
    """Whether a connection that forgets waits for a lock."""
    async with engine.connect() as connection:
        found = await connection.exec_driver_sql(
            "SELECT count(*) FROM pg_stat_activity "
            f"WHERE application_name = '{FORGETTING}' AND wait_event_type = 'Lock'"
        )
        return found.scalar_one() > 0


async def locked_now(connection: Any, drop_in_id: UUID) -> bool:
    """Whether the connection got the Drop In at once: not if another transaction holds it."""
    try:
        async with connection.begin_nested():
            await connection.execute(
                text("SELECT 1 FROM drop_ins.drop_ins WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": drop_in_id},
            )
    except DBAPIError as error:
        assert "could not obtain lock" in str(error)
        return False
    return True


async def forget_home(store: PostgresStore, home_id: UUID) -> None:
    async with store.transaction() as transaction:
        await transaction.forget_home(home_id)


async def end_all(store: PostgresStore, _home_id: UUID) -> None:
    async with store.transaction() as transaction:
        await transaction.end_all(EndReason.NOT_ALLOWED, datetime.now(UTC))


async def end_member(store: PostgresStore, home_id: UUID) -> None:
    async with store.transaction() as transaction:
        await transaction.end_member(home_id, MEMBER, EndReason.NOT_ALLOWED, datetime.now(UTC))


async def end_session(store: PostgresStore, _home_id: UUID) -> None:
    async with store.transaction() as transaction:
        await transaction.end_session(SESSION, EndReason.NOT_ALLOWED, datetime.now(UTC))


async def delete_ended(store: PostgresStore, home_id: UUID) -> None:
    async with store.transaction() as transaction:
        await transaction.delete_ended(home_id)


def reading_rows_as_stored(engine: AsyncEngine) -> None:
    """Have each connection of ``engine`` read a table's rows in the order that they are
    stored, as PostgreSQL may for a large table, and through no index, whose order may be
    the ids' own: a statement that does not hold its Drop Ins by id first then meets the
    largest first (PostgreSQL 18, Planner Method Configuration, read 2026-12-25)."""

    @event.listens_for(engine.sync_engine, "connect")
    def stored_order(connection: Any, _record: Any) -> None:
        connection.run_async(lambda driver: driver.execute("SET enable_indexscan = off"))
        connection.run_async(lambda driver: driver.execute("SET enable_bitmapscan = off"))


@pytest.mark.parametrize(
    "holding",
    [forget_home, end_all, end_member, end_session, delete_ended],
    ids=["home", "switch", "person", "session", "records"],
)
async def test_a_statement_holds_its_drop_ins_in_the_order_of_their_ids(
    cloud, engine, holding
) -> None:
    """A home's deletion, the switch's turn off, a person's leaving, a session's end and the
    deletion of a home's records; written in the reverse order, so that a scan finds the
    largest first. Its connection reads through no index, which may give the ids' order by
    chance of the plan: through one, a plain UPDATE of the records went unseen."""
    store = PostgresStore(engine)
    home_id = uuid.uuid7()
    ids = sorted(uuid.uuid7() for _ in range(3))
    for drop_in_id in reversed(ids):
        drop_in = await added(
            store, home_id=home_id, drop_in_id=drop_in_id, member_id=MEMBER, session_id=SESSION
        )
        if holding is delete_ended:
            # Records, which alone it deletes.
            async with store.transaction() as transaction:
                assert await transaction.end(drop_in.id, EndReason.USER, datetime.now(UTC))
    smallest, largest = ids[0], ids[-1]
    elsewhere = create_engine(cloud.database, cloud.settings.database, FORGETTING)
    reading_rows_as_stored(elsewhere)
    try:
        async with engine.connect() as holder:
            await holder.begin()
            # Something holds the largest...
            assert await locked_now(holder, largest)
            forgetting = asyncio.create_task(holding(PostgresStore(elsewhere), home_id))

            async def stalled() -> bool:
                return await waiting(engine)

            await until(stalled)
            # ...so the statement, waiting for it, holds each one before it.
            assert not await locked_now(holder, smallest)
            await holder.rollback()
        await asyncio.wait_for(forgetting, 5)
    finally:
        await elsewhere.dispose()
    rows = await cloud.sql("SELECT start_time, end_reason FROM drop_ins.drop_ins")
    reasons = {forget_home: [], delete_ended: ["user"] * 3}.get(holding, ["not_allowed"] * 3)
    assert [row.end_reason for row in rows] == reasons
    # Deleted records stay as no record, which the sweep removes (ADR-0022).
    assert all((row.start_time is None) == (holding is delete_ended) for row in rows)


# A request in flight as its home, or the session of the person's app, goes.


@dataclass
class Leaving:
    """The accounts, as the home goes, or the session of the person's app ends if
    ``session_ends``, between a request's first check of its person and the check once its
    Drop In is stored."""

    found: Person
    session_ends: bool
    asked: int = 0
    authenticated: int = 0

    async def principal(self, access_token: str) -> Principal:
        self.authenticated += 1
        if self.session_ends:
            raise Unauthenticated("the session has ended")
        return Principal(uuid.uuid7(), uuid.uuid7())

    async def person(self, account_id: UUID, home_id: UUID) -> Person | None:
        self.asked += 1
        return self.found if self.asked == 1 else None


@dataclass
class Devices:
    """A device that takes Drop Ins, its control channel open; what it was sent."""

    target_of: Target
    sent: list[ConversationStart] = field(default_factory=list)

    async def target(self, home_id: UUID, device_id: UUID) -> Target | None:
        return self.target_of

    async def count_relay(self, account_id: UUID, device_id: UUID) -> float:
        raise AssertionError("a request that its home's going refuses counts for no rate")

    async def give_back_relay(self, account_id: UUID, device_id: UUID) -> None:
        raise AssertionError("what counted nothing gives nothing back")

    async def start(
        self, device_id: UUID, connection: UUID, start: ConversationStart, *, by: float
    ) -> Replied:
        self.sent.append(start)
        raise AssertionError("the device is asked nothing")


@pytest.mark.parametrize(
    ("session_ends", "problem", "asked"),
    [(False, NotFound, 2), (True, Unauthenticated, 1)],
    ids=["home", "session"],
)
async def test_a_drop_in_asked_for_as_its_home_goes_is_not_kept(
    cloud, engine, session_ends, problem, asked
) -> None:
    """The session of the person's app, and their person, are checked again once it is
    stored: the home's deletion, or the session's end, either finds it, or came before that
    check, which forgets it, and the device is asked nothing (PRIV-4)."""
    await DropIns(engine, rooms=None).turn(True)
    device_id = uuid.uuid7()
    found = Person(uuid.uuid7(), "Linh", owns=False)
    leaving = Leaving(found, session_ends)
    takes = Target(device_id, "Bi", takes=True, on=True, allowed=True, connection=uuid.uuid7())
    devices = Devices(takes)
    rooms = Rooms()
    service = DropInsService(
        settings=cloud.settings.drop_ins,
        app_api=cloud.settings.app_api,
        answer_timeout=cloud.settings.devices.device_answer_timeout,
        store=PostgresStore(engine),
        people=leaving,
        devices=devices,
        rooms=rooms,
    )
    principal = Principal(uuid.uuid7(), uuid.uuid7())
    key = IdempotencyKey(uuid.uuid7(), b"a request")
    with pytest.raises(problem):
        await service.start("an access token", principal, uuid.uuid7(), device_id, key)
    assert (leaving.authenticated, leaving.asked) == (1, asked)
    assert (devices.sent, rooms.opened, rooms.tokens) == ([], [], [])
    [[kept]] = await cloud.sql("SELECT count(*) FROM drop_ins.drop_ins")
    assert kept == 0

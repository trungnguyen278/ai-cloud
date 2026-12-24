# SPDX-License-Identifier: MIT
"""What Drop In ends as the accounts say that what allowed one went: the Drop Ins of a person
who leaves a home, or is removed from it, and those that a session of an app asked for, as it
ends, end not_allowed, under way or waiting for their device, and their records stay (the app
API 1.17, Dropping in; docs/decisions/0022-drop-in-records.md, decision 1)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

import pytest
from app_api import Cloud, bearer
from device import Device
from drop_in_rows import added, ends_written, why
from events_module import EVENTS, until
from rooms import KEYS as LIVEKIT_KEYS
from rooms import Rooms

from ai_cloud.accounts.api import MemberRemoved, SessionEnded
from ai_cloud.devices.api import EndReason
from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.domain.model import DropIn
from ai_cloud.drop_ins.service import Endings
from ai_cloud.entry import worker
from ai_cloud.entry.worker import WorkerSecrets, serve
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio

LEFT = "the Drop Ins of a person who left a home ended"
SESSION_ENDED = "the Drop Ins of a session that ended ended"


@pytest.fixture
async def store(cloud: Cloud) -> AsyncIterator[PostgresStore]:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield PostgresStore(engine)
    finally:
        await engine.dispose()


def told(fact: MemberRemoved | SessionEnded) -> Event:
    """The accounts' event of ``fact``, as the worker hands it to a consumer."""
    return Event(uuid.uuid7(), "/accounts", fact.TYPE, fact.subject, datetime.now(UTC), fact.data())


async def recorded(
    store: PostgresStore,
    *,
    home_id: UUID | None = None,
    member_id: UUID | None = None,
    session_id: UUID | None = None,
) -> DropIn:
    """A record: a Drop In that its device took, ended by the person."""
    drop_in = await added(store, home_id=home_id, member_id=member_id, session_id=session_id)
    async with store.transaction() as transaction:
        assert await transaction.end(drop_in.id, EndReason.USER, datetime.now(UTC))
    return drop_in


async def test_a_person_s_drop_ins_end_as_they_leave_the_home(cloud, store, caplog) -> None:
    """Those under way and those that wait for their device, in that home, each with an end's
    event, which closes its room and has its device's session end it. Their records stay, as
    they ended, and so do the Drop Ins of others, and the person's in another home. Told again,
    nothing more ends, and nothing is said."""
    home_id, member_id = uuid.uuid7(), uuid.uuid7()
    live = await added(store, home_id=home_id, member_id=member_id)
    pending = await added(store, home_id=home_id, member_id=member_id, started=False)
    record = await recorded(store, home_id=home_id, member_id=member_id)
    another = await added(store, home_id=home_id)
    elsewhere = await added(store, member_id=member_id)
    written = await ends_written(cloud)
    endings = Endings(store)
    removed = told(MemberRemoved(home_id, member_id, uuid.uuid7()))
    await endings.member_removed(removed)
    assert [await why(cloud, each) for each in (live, pending, record, another, elsewhere)] == [
        "not_allowed",
        "not_allowed",
        "user",
        None,
        None,
    ]
    assert sorted((await ends_written(cloud))[len(written) :]) == sorted(
        [str(live.id), str(pending.id)]
    )
    [said] = [r for r in caplog.records if r.getMessage() == LEFT]
    assert (said.home, said.drop_ins) == (str(home_id), 2)
    caplog.clear()
    written = await ends_written(cloud)
    await endings.member_removed(removed)
    assert await ends_written(cloud) == written
    assert not [r for r in caplog.records if r.getMessage() == LEFT]


async def test_a_session_s_drop_ins_end_with_it(cloud, store, caplog) -> None:
    """Those that it asked for, in any home, under way or waiting for their device; the records
    that it asked for stay, as they ended, and so do the Drop Ins of other sessions."""
    session_id = uuid.uuid7()
    live = await added(store, session_id=session_id)
    pending = await added(store, session_id=session_id, started=False)
    record = await recorded(store, session_id=session_id)
    another = await added(store)
    written = await ends_written(cloud)
    endings = Endings(store)
    ended = told(SessionEnded(session_id, uuid.uuid7()))
    await endings.session_ended(ended)
    assert [await why(cloud, each) for each in (live, pending, record, another)] == [
        "not_allowed",
        "not_allowed",
        "user",
        None,
    ]
    assert sorted((await ends_written(cloud))[len(written) :]) == sorted(
        [str(live.id), str(pending.id)]
    )
    [said] = [r for r in caplog.records if r.getMessage() == SESSION_ENDED]
    assert (said.session, said.drop_ins) == (str(session_id), 2)
    caplog.clear()
    written = await ends_written(cloud)
    await endings.session_ended(ended)
    assert await ends_written(cloud) == written
    assert not [r for r in caplog.records if r.getMessage() == SESSION_ENDED]


async def test_the_worker_ends_the_drop_ins_of_who_leaves_and_of_a_session_that_ends(
    cloud, store, make_settings, monkeypatch
) -> None:
    """The accounts' events reach Drop In's consumers: a member who leaves the home, and the
    session of an app that signs out. Each Drop In waits for a device of the home, with a
    LiveKit server named, so that no sweep of the worker's ends it."""
    family = await cloud.family()
    home_id = uuid.UUID(family.home["id"])
    tokens = await cloud.sign_in("an@example.com", "An", label="Phone")
    [[session_id]] = await cloud.sql("SELECT id FROM accounts.sessions WHERE label = 'Phone'")
    first, second, third = devices = [Device() for _ in range(3)]
    for number, device in enumerate(devices, start=1):
        await cloud.add_device(family.owner, family.home, device, name=f"Robot {number}")
    member_id = uuid.UUID(family.ids["member"])
    leaving = await added(store, first.id, home_id=home_id, member_id=member_id, started=False)
    signed_out = await added(
        store, second.id, home_id=home_id, session_id=session_id, started=False
    )
    staying = await added(store, third.id, home_id=home_id, started=False)
    monkeypatch.setattr(worker, "livekit_client", lambda *_: Rooms())
    stop = asyncio.Event()
    secrets = WorkerSecrets(cloud.database, cloud.redis_url, LIVEKIT_KEYS)
    settings = make_settings(events=EVENTS)
    running = asyncio.create_task(serve(settings, secrets, stop))
    try:
        left = await cloud.http.delete(
            f"{family.path}/members/{family.ids['member']}", headers=bearer(family.member)
        )
        assert left.status_code == 204, left.text
        revoked = await cloud.revoke(tokens["refresh_token"])
        assert revoked.status_code == 200, revoked.text

        async def both_ended() -> bool:
            return [await why(cloud, each) for each in (leaving, signed_out)] == ["not_allowed"] * 2

        await until(both_ended)
    finally:
        stop.set()
        await asyncio.wait_for(running, 10)
    assert await why(cloud, staying) is None

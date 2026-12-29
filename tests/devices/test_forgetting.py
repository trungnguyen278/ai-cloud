# SPDX-License-Identifier: MIT
"""What the devices forget when the accounts say that a home, a person's place in it, or an
account is gone: a deleted home's devices are revoked, and nothing that a request racing the
deletion keeps outlives it, a challenge or a registration (docs/decisions/0009-domain-events.md,
docs/decisions/0010-device-registrations.md). Those that forget the same rows at once, or a
removal with them, take them in one order."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import redis.asyncio
from app_api import Cloud, bearer
from device import Device
from events_module import EVENTS, until
from lowests import Lowests
from records import Records
from releases import Releases
from rooms import KEYS as LIVEKIT_KEYS
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import AccountDeleted, HomeDeleted, MemberRemoved
from ai_cloud.devices.adapters.postgres import PostgresStore
from ai_cloud.devices.api import DeviceRemoved, consumers
from ai_cloud.devices.domain.errors import NotFound, RegistrationInvalid
from ai_cloud.devices.domain.model import (
    Answer,
    Challenge,
    DeviceKey,
    challenge_hash,
    new_challenge,
)
from ai_cloud.devices.domain.model import Device as Held
from ai_cloud.devices.ports import Transaction
from ai_cloud.devices.service import DevicesService, Forgetting
from ai_cloud.devices.service.links import Links
from ai_cloud.entry.worker import WorkerSecrets, serve
from ai_cloud.shared.app_api import IdempotencyKey
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event

pytestmark = pytest.mark.anyio

# The names in PostgreSQL of the connections that forget or remove, so that a test sees
# them wait.
FORGETTING = "ai-cloud tests forgetting"
REMOVING = "ai-cloud tests removing"
NOTHING = {"devices": 0, "challenges": 0, "idempotency_keys": 0}


@pytest.fixture
async def engine(cloud: Cloud) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield engine
    finally:
        await engine.dispose()


def event(kind: Any, **data: str) -> Event:
    """An event of the accounts', as the worker hands it to a consumer."""
    return Event(uuid.uuid7(), "/accounts", kind.TYPE, "subject", datetime.now(UTC), data)


async def deliver(cloud: Cloud, engine: AsyncEngine) -> None:
    """Hand every event the accounts wrote to the devices' consumers, as the worker would."""
    client = redis.asyncio.Redis.from_url(cloud.redis_url)
    try:
        handlers = {
            type_: handler
            for consumer in consumers(cloud.settings.devices, engine, client)
            for type_, handler in consumer.handlers.items()
        }
        for row in await cloud.sql("SELECT * FROM accounts.outbox ORDER BY seq"):
            if row.type in handlers:
                await handlers[row.type](
                    Event(row.id, "/accounts", row.type, row.subject, row.create_time, row.data)
                )
    finally:
        await client.aclose()


async def delete_home(cloud: Cloud, tokens: dict[str, Any], home: dict[str, Any]) -> None:
    response = await cloud.http.post(
        f"/app/v1/homes/{home['id']}:delete",
        json={"id_token": await cloud.id_token()},
        headers=bearer(tokens),
    )
    assert response.status_code == 204, response.text


async def kept_for(cloud: Cloud, column: str, value: UUID | str) -> dict[str, int]:
    """What the devices keep for a home, or an account: by ``column``, ``value``."""
    found = {}
    for table in ("devices", "challenges", "idempotency_keys"):
        if table == "devices" and column != "home_id":
            continue
        [[count]] = await cloud.sql(
            f"SELECT count(*) FROM devices.{table} WHERE {column} = :value",
            value=uuid.UUID(str(value)),
        )
        found[table] = count
    return found


async def test_deleting_a_home_revokes_its_devices(cloud, engine, caplog) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    kept = await cloud.create_home(tokens, name="Nhà khác")
    device = Device()
    await cloud.add_device(tokens, home, device)
    await cloud.add_device(tokens, home, Device())
    # A refusal that used its challenge, whose answer shows no device.
    issued = await cloud.challenge(tokens, home)
    forged = Device().registration(issued["challenge"], issued["server"], signer=Device().key)
    assert (await cloud.register(tokens, home, forged)).status_code == 400
    await cloud.challenge(tokens, home)
    await cloud.add_device(tokens, kept, Device())
    assert await kept_for(cloud, "home_id", home["id"]) == {
        "devices": 2,
        "challenges": 1,
        "idempotency_keys": 3,
    }
    await delete_home(cloud, tokens, home)
    await deliver(cloud, engine)
    assert await kept_for(cloud, "home_id", home["id"]) == NOTHING
    [revoked] = [
        r for r in caplog.records if r.getMessage() == "a deleted home's devices are revoked"
    ]
    assert (revoked.home, revoked.devices) == (home["id"], 2)
    [[keys]] = await cloud.sql("SELECT count(*) FROM devices.keys")
    assert keys == 1
    assert len(await cloud.devices(tokens, kept)) == 1
    # The cloud forgot the device's key: set up again, it is a new device, in any home.
    await cloud.add_device(tokens, kept, device)
    # Forgetting again what is gone does nothing, and says nothing.
    caplog.clear()
    await deliver(cloud, engine)
    assert len(await cloud.devices(tokens, kept)) == 2
    assert not [r for r in caplog.records if r.name == "ai_cloud.devices.service"]


async def test_deleting_an_account_forgets_what_it_asked_for(cloud, engine) -> None:
    family = await cloud.family()
    await cloud.add_device(family.second, family.home, Device())
    await cloud.challenge(family.second, family.home)
    await cloud.add_device(family.owner, family.home, Device())
    second = await cloud.account(family.second)
    response = await cloud.http.post(
        "/app/v1/account:delete",
        json={"id_token": await cloud.id_token("an@example.com", "An")},
        headers=bearer(family.second),
    )
    assert response.status_code == 204, response.text
    await deliver(cloud, engine)
    assert await kept_for(cloud, "account_id", second["id"]) == {
        "challenges": 0,
        "idempotency_keys": 0,
    }
    # The devices are the home's, and stay, as do the others' answers.
    assert len(await cloud.devices(family.owner, family.home)) == 2
    [[answers]] = await cloud.sql("SELECT count(*) FROM devices.idempotency_keys")
    assert answers == 1


async def kept_for_member(cloud: Cloud, home_id: UUID | str, account_id: UUID | str) -> int:
    """How many challenges and first answers the devices keep of an account in a home."""
    found = 0
    for table in ("challenges", "idempotency_keys"):
        [[count]] = await cloud.sql(
            f"SELECT count(*) FROM devices.{table} WHERE home_id = :home AND account_id = :account",
            home=uuid.UUID(str(home_id)),
            account=uuid.UUID(str(account_id)),
        )
        found += count
    return found


@pytest.mark.parametrize("how", ["leaves", "is removed"])
async def test_a_person_who_leaves_a_home_takes_what_they_asked_for_there(
    cloud, engine, how: str
) -> None:
    family = await cloud.family()
    second = (await cloud.account(family.second))["id"]
    owner = (await cloud.account(family.owner))["id"]
    theirs = await cloud.create_home(family.second, name="Nhà An")
    await cloud.add_device(family.owner, family.home, Device())
    await cloud.add_device(family.second, family.home, Device())
    await cloud.challenge(family.second, family.home)
    await cloud.add_device(family.second, theirs, Device())
    await cloud.challenge(family.second, theirs)
    assert await kept_for_member(cloud, family.home["id"], second) == 2
    remover = family.second if how == "leaves" else family.owner
    removed = await cloud.http.delete(
        f"{family.path}/members/{family.ids['second']}", headers=bearer(remover)
    )
    assert removed.status_code == 204, removed.text
    await deliver(cloud, engine)
    assert await kept_for_member(cloud, family.home["id"], second) == 0
    # The devices are the home's, and stay; what they asked for in their own home stays, and
    # what the others asked for in this one.
    assert len(await cloud.devices(family.owner, family.home)) == 2
    assert await kept_for_member(cloud, theirs["id"], second) == 2
    assert await kept_for_member(cloud, family.home["id"], owner) == 1
    # A profile, who has no account, asked for nothing.
    profile = await cloud.http.delete(
        f"{family.path}/members/{family.ids['profile']}", headers=bearer(family.owner)
    )
    assert profile.status_code == 204
    await deliver(cloud, engine)
    assert len(await cloud.devices(family.owner, family.home)) == 2


async def test_the_worker_revokes_a_deleted_home_s_devices(cloud, make_settings) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    await cloud.add_device(tokens, home, Device())
    stop = asyncio.Event()
    secrets = WorkerSecrets(cloud.database, cloud.redis_url, LIVEKIT_KEYS)
    running = asyncio.create_task(serve(make_settings(events=EVENTS), secrets, stop))
    try:
        await delete_home(cloud, tokens, home)

        async def revoked() -> bool:
            return (await kept_for(cloud, "home_id", home["id"]))["devices"] == 0

        await until(revoked)
    finally:
        stop.set()
        await asyncio.wait_for(running, 10)


# Races: a registration in flight as its home, or its account, goes.


async def issued(engine: AsyncEngine, home_id: UUID, account_id: UUID) -> str:
    """A challenge for the home, issued to the account."""
    challenge = new_challenge()
    now = datetime.now(UTC)
    async with PostgresStore(engine).transaction() as store:
        await store.add_challenge(
            challenge_hash(challenge),
            Challenge(home_id, account_id, now, now + timedelta(minutes=5)),
        )
    return challenge


async def registering(store: Transaction, challenge: str, home_id: UUID, account_id: UUID) -> None:
    """What a registration does, up to its end: it uses its challenge, adds its device, and
    keeps its answer."""
    now = datetime.now(UTC)
    device = Device()
    await store.hold_home(home_id)
    assert await store.use_challenge(challenge_hash(challenge), home_id, account_id, now)
    assert await store.add_device(
        Held(device.id, home_id, now, None, "Robot", 1), DeviceKey(device.thumbprint, device.jwk)
    )
    key = IdempotencyKey(uuid.uuid7(), b"what it asked")
    await store.add_first_answer(account_id, key, home_id, device.id, Answer(201, {}), now)


async def waiting(engine: AsyncEngine, name: str = FORGETTING) -> bool:
    """Whether a connection of that name waits for a lock."""
    async with engine.connect() as connection:
        found = await connection.exec_driver_sql(
            "SELECT count(*) FROM pg_stat_activity "
            f"WHERE application_name = '{name}' AND wait_event_type = 'Lock'"
        )
        return found.scalar_one() > 0


async def forgotten_while_registering(
    cloud: Cloud,
    engine: AsyncEngine,
    home_id: UUID,
    account_id: UUID,
    forget: Callable[[Forgetting], Awaitable[None]],
) -> None:
    """Forget, on a connection of its own, while a registration that used its challenge has
    not ended: the forgetting waits for it."""
    challenge = await issued(engine, home_id, account_id)
    elsewhere = create_engine(cloud.database, cloud.settings.database, FORGETTING)
    try:
        async with PostgresStore(engine).transaction() as store:
            await registering(store, challenge, home_id, account_id)
            forgetting = asyncio.create_task(
                forget(Forgetting(PostgresStore(elsewhere), Unheard(), Records()))
            )

            async def stalled() -> bool:
                return await waiting(engine)

            await until(stalled)
        await asyncio.wait_for(forgetting, 5)
    finally:
        await elsewhere.dispose()


async def test_a_registration_as_its_home_goes_goes_with_it(cloud, engine) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    deleted = event(HomeDeleted, home_id=str(home_id))
    await forgotten_while_registering(
        cloud, engine, home_id, account_id, lambda forgetting: forgetting.home_deleted(deleted)
    )
    assert await kept_for(cloud, "home_id", home_id) == NOTHING
    [[keys]] = await cloud.sql("SELECT count(*) FROM devices.keys")
    assert keys == 0


async def test_a_registration_as_its_account_goes_keeps_nothing_of_it(cloud, engine) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    deleted = event(AccountDeleted, account_id=str(account_id))
    await forgotten_while_registering(
        cloud, engine, home_id, account_id, lambda forgetting: forgetting.account_deleted(deleted)
    )
    assert await kept_for(cloud, "account_id", account_id) == {
        "challenges": 0,
        "idempotency_keys": 0,
    }
    # The device is its home's.
    assert (await kept_for(cloud, "home_id", home_id))["devices"] == 1


async def test_a_registration_as_its_person_leaves_keeps_nothing_of_them(cloud, engine) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    removed = event(
        MemberRemoved,
        home_id=str(home_id),
        member_id=str(uuid.uuid7()),
        account_id=str(account_id),
    )
    await forgotten_while_registering(
        cloud, engine, home_id, account_id, lambda forgetting: forgetting.member_removed(removed)
    )
    assert await kept_for_member(cloud, home_id, account_id) == 0
    # The device is its home's.
    assert (await kept_for(cloud, "home_id", home_id))["devices"] == 1


class Managing:
    """What the accounts said before the home or the account went: the account manages the
    home."""

    async def account(self, access_token: str) -> UUID:
        raise AssertionError("not asked")

    async def in_home(self, account_id: UUID, home_id: UUID) -> bool:
        return True


class Unlimited:
    async def wait(self, *subjects: str) -> float:
        return 0.0

    async def give_back(self, *subjects: str) -> None:
        pass


class Unswitched:
    """The service's switch of Drop In, never turned on: off, as it starts."""

    async def allowed(self) -> bool:
        return False


class Absent:
    """A presence where no device is connected."""

    async def connected(self, device_ids: Collection[UUID]) -> set[UUID]:
        return set()


class Unheard:
    """Hints that reach no replica."""

    async def publish(self, device_ids: Collection[UUID]) -> None:
        pass


def forget(forgetting: Forgetting, gone: str, home_id: UUID, account_id: UUID) -> Any:
    """What the devices do once the home, the person's place in it, or the account went."""
    match gone:
        case "home":
            return forgetting.home_deleted(event(HomeDeleted, home_id=str(home_id)))
        case "member":
            data = {"home_id": str(home_id), "member_id": str(uuid.uuid7())}
            return forgetting.member_removed(
                event(MemberRemoved, **data, account_id=str(account_id))
            )
        case _:
            return forgetting.account_deleted(event(AccountDeleted, account_id=str(account_id)))


@pytest.mark.parametrize("gone", ["home", "member", "account"])
async def test_a_registration_after_its_home_or_account_went_adds_nothing(
    cloud, engine, gone: str
) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    service = DevicesService(
        settings=cloud.settings.devices,
        app_api=cloud.settings.app_api,
        store=PostgresStore(engine),
        people=Managing(),
        presence=Absent(),
        sessions=Records(),
        hints=Unheard(),
        challenge_rate=Unlimited(),
        relay_rate=Unlimited(),
        lowests=Lowests(),
        releases=Releases(),
        requests=None,  # type: ignore[arg-type]  # no update request here
        drop_ins=Unswitched(),
    )
    challenge = await service.issue_challenge(account_id, home_id)
    await forget(Forgetting(PostgresStore(engine), Unheard(), Records()), gone, home_id, account_id)
    signed = Device().registration(challenge.challenge, challenge.server)
    with pytest.raises(RegistrationInvalid):
        await service.register(
            account_id,
            home_id,
            signed,
            "Robot",
            IdempotencyKey(uuid.uuid7(), b"what it asked"),
            lambda _outcome: Answer(201, {}),
        )
    assert await kept_for(cloud, "home_id", home_id) == NOTHING


async def test_a_removal_waits_for_a_registration_in_its_home(cloud, engine) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    home_id = uuid.UUID(home["id"])
    elsewhere = create_engine(cloud.database, cloud.settings.database, REMOVING)
    service = DevicesService(
        settings=cloud.settings.devices,
        app_api=cloud.settings.app_api,
        store=PostgresStore(elsewhere),
        people=Managing(),
        presence=Absent(),
        sessions=Records(),
        hints=Unheard(),
        challenge_rate=Unlimited(),
        relay_rate=Unlimited(),
        lowests=Lowests(),
        releases=Releases(),
        requests=None,  # type: ignore[arg-type]  # no update request here
        drop_ins=Unswitched(),
    )
    try:
        async with PostgresStore(engine).transaction() as store:
            # The device registers again: it holds the home, and finds itself there.
            await store.hold_home(home_id)
            assert await store.device(device.id) is not None
            removing = asyncio.create_task(service.remove(uuid.uuid7(), home_id, device.id))

            async def stalled() -> bool:
                return await waiting(engine, REMOVING)

            await until(stalled)
            # Its answer shows the device, which is still there.
            now = datetime.now(UTC)
            key = IdempotencyKey(uuid.uuid7(), b"what it asked")
            shown = Answer(200, {})
            await store.add_first_answer(uuid.uuid7(), key, home_id, device.id, shown, now)
        await asyncio.wait_for(removing, 5)
    finally:
        await elsewhere.dispose()
    # The removal came after, and took the answer that showed the device along.
    assert await kept_for(cloud, "home_id", home_id) == NOTHING


class Leaving:
    """The accounts, while the home, the person's place in it, or the account goes: the first
    check of the person finds them managing the home, and the deletion's handler runs
    meanwhile; every check after finds nothing."""

    def __init__(self, gone: Callable[[], Awaitable[None]]) -> None:
        self._gone = gone
        self._checked = False

    async def account(self, access_token: str) -> UUID:
        raise AssertionError("not asked")

    async def in_home(self, account_id: UUID, home_id: UUID) -> bool:
        if self._checked:
            return False
        self._checked = True
        await self._gone()
        return True


@pytest.mark.parametrize("gone", ["home", "member", "account"])
async def test_a_challenge_issued_as_its_home_or_person_goes_is_not_kept(
    cloud, engine, gone: str
) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    forgetting = Forgetting(PostgresStore(engine), Unheard(), Records())
    service = DevicesService(
        settings=cloud.settings.devices,
        app_api=cloud.settings.app_api,
        store=PostgresStore(engine),
        people=Leaving(lambda: forget(forgetting, gone, home_id, account_id)),
        presence=Absent(),
        sessions=Records(),
        hints=Unheard(),
        challenge_rate=Unlimited(),
        relay_rate=Unlimited(),
        lowests=Lowests(),
        releases=Releases(),
        requests=None,  # type: ignore[arg-type]  # no update request here
        drop_ins=Unswitched(),
    )
    with pytest.raises(NotFound):
        await service.issue_challenge(account_id, home_id)
    assert await kept_for(cloud, "home_id", home_id) == NOTHING


async def test_a_removal_takes_a_device_s_answers_before_the_device(cloud, engine) -> None:
    """As a home's forgetting does, so that the two never wait for each other in a circle."""
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    elsewhere = create_engine(cloud.database, cloud.settings.database, REMOVING)
    service = DevicesService(
        settings=cloud.settings.devices,
        app_api=cloud.settings.app_api,
        store=PostgresStore(elsewhere),
        people=Managing(),
        presence=Absent(),
        sessions=Records(),
        hints=Unheard(),
        challenge_rate=Unlimited(),
        relay_rate=Unlimited(),
        lowests=Lowests(),
        releases=Releases(),
        requests=None,  # type: ignore[arg-type]  # no update request here
        drop_ins=Unswitched(),
    )
    rows = {"device": device.id}
    try:
        async with engine.begin() as forgetting:
            # A home's forgetting holds the answer that shows the device...
            await forgetting.execute(
                text("SELECT 1 FROM devices.idempotency_keys WHERE device_id = :device FOR UPDATE"),
                rows,
            )
            removing = asyncio.create_task(
                service.remove(uuid.uuid7(), uuid.UUID(home["id"]), device.id)
            )

            async def stalled() -> bool:
                return await waiting(engine, REMOVING)

            await until(stalled)
            # ...then takes the device, which the removal, waiting, does not hold.
            await forgetting.execute(
                text("SELECT 1 FROM devices.devices WHERE id = :device FOR UPDATE NOWAIT"), rows
            )
        await asyncio.wait_for(removing, 5)
    finally:
        await elsewhere.dispose()
    assert await kept_for(cloud, "home_id", home["id"]) == NOTHING


async def test_a_leave_takes_a_device_s_answers_before_the_device(cloud, engine) -> None:
    """As the app's removal does (the cloud link's leave, since 3.2)."""
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    async with PostgresStore(engine).transaction() as store:
        held = await store.device(device.id)
    assert held is not None
    elsewhere = create_engine(cloud.database, cloud.settings.database, REMOVING)
    links = Links(
        settings=cloud.settings.devices.link,
        leeway=0,
        tokens=None,  # type: ignore[arg-type]  # no handshake here
        store=PostgresStore(elsewhere),
        presence=Absent(),  # type: ignore[arg-type]
        sessions=None,  # type: ignore[arg-type]  # no session here
        hints=Unheard(),  # type: ignore[arg-type]
        connection_rate=None,  # type: ignore[arg-type]  # no handshake here
        lowests=Lowests(),
        releases=Releases(),
        relay=None,  # type: ignore[arg-type]  # no update request here
        conversations=None,  # type: ignore[arg-type]  # no conversation here
        answer_timeout=1,
    )
    # What a session knows of its device's registration.
    session = SimpleNamespace(
        device_id=device.id, home_id=held.home_id, registered=held.create_time
    )
    rows = {"device": device.id}
    try:
        async with engine.begin() as forgetting:
            # A home's forgetting holds the answer that shows the device...
            await forgetting.execute(
                text("SELECT 1 FROM devices.idempotency_keys WHERE device_id = :device FOR UPDATE"),
                rows,
            )
            leaving = asyncio.create_task(links.remove(session))  # type: ignore[arg-type]

            async def stalled() -> bool:
                return await waiting(engine, REMOVING)

            await until(stalled)
            # ...then takes the device, which the leave, waiting, does not hold.
            await forgetting.execute(
                text("SELECT 1 FROM devices.devices WHERE id = :device FOR UPDATE NOWAIT"), rows
            )
        assert await asyncio.wait_for(leaving, 5) is True
    finally:
        await elsewhere.dispose()
    assert await kept_for(cloud, "home_id", home["id"]) == NOTHING
    assert await removals(cloud) == [DeviceRemoved(device.id, held.home_id, held.create_time)]


async def removals(cloud: Cloud) -> list[DeviceRemoved]:
    """The removals that the devices' outbox holds, in the order written."""
    rows = await cloud.sql("SELECT type, subject, data FROM devices.outbox ORDER BY seq")
    assert all(row.type == DeviceRemoved.TYPE for row in rows)
    assert [row.subject for row in rows] == [row.data["device_id"] for row in rows]
    return [DeviceRemoved.from_data(row.data) for row in rows]


async def test_each_removal_of_a_device_tells_the_other_modules(cloud, engine) -> None:
    """With its registration, in the transaction that removes it, so that what they keep of
    it goes (the cloud link, leave: "deletes what it keeps of the device"): the app's
    removal, and a deleted home's, of each of its devices. A removal that finds nothing tells
    nothing, nor does another home's device."""
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    elsewhere = await cloud.create_home(tokens, name="Nhà khác")
    removed, staying = Device(), Device()
    for each in (removed, staying):
        await cloud.add_device(tokens, home, each)
    await cloud.add_device(tokens, elsewhere, Device())
    rows = await cloud.sql("SELECT id, create_time FROM devices.devices")
    registered = {row.id: row.create_time for row in rows}
    home_id = UUID(home["id"])
    path = f"/app/v1/homes/{home['id']}/devices/{removed.id}"
    assert (await cloud.http.delete(path, headers=bearer(tokens))).status_code == 204
    assert (await cloud.http.delete(path, headers=bearer(tokens))).status_code == 404
    first = DeviceRemoved(removed.id, home_id, registered[removed.id])
    assert await removals(cloud) == [first]
    await delete_home(cloud, tokens, home)
    await deliver(cloud, engine)
    await deliver(cloud, engine)
    second = DeviceRemoved(staying.id, home_id, registered[staying.id])
    assert await removals(cloud) == [first, second]


# Others' devices and answers, so that PostgreSQL reads by index, as it does at volume: an index
# gives the rows in its own order.
OTHERS = 20_000
SHARED = 40


async def test_an_owner_s_home_and_account_are_forgotten_at_once(cloud, engine) -> None:
    """When an owner's account goes, and its home with it, two consumers forget the rows they
    share at once: each takes them in the order of their keys, so neither waits for the other
    in a circle. Taken in the orders of two indexes, they deadlocked."""
    await cloud.sql(
        "INSERT INTO devices.devices (id, home_id, create_time, version) "
        "SELECT gen_random_uuid(), gen_random_uuid(), now(), 1 FROM generate_series(1, :count)",
        count=OTHERS,
    )
    await cloud.sql(
        "INSERT INTO devices.idempotency_keys "
        "(account_id, key, fingerprint, home_id, device_id, status, answer, create_time) "
        "SELECT gen_random_uuid(), gen_random_uuid(), decode('00', 'hex'), home_id, id, 201, "
        "'{}', now() FROM devices.devices"
    )
    for table in ("devices", "idempotency_keys"):
        await cloud.sql(f"ANALYZE devices.{table}")
    engines = [
        create_engine(cloud.database, cloud.settings.database, f"{FORGETTING} {each}")
        for each in range(2)
    ]
    try:
        for _ in range(5):
            home_id, account_id = uuid.uuid7(), uuid.uuid7()
            now = datetime.now(UTC)
            # The answers' keys run against the order of the devices they show.
            keys = sorted((uuid.uuid4() for _ in range(SHARED)), reverse=True)
            async with PostgresStore(engine).transaction() as store:
                for key in keys:
                    device = Device()
                    held = Held(device.id, home_id, now, None, "Robot", 1)
                    await store.add_device(held, DeviceKey(device.thumbprint, device.jwk))
                    await store.add_first_answer(
                        account_id,
                        IdempotencyKey(key, b"what it asked"),
                        home_id,
                        device.id,
                        Answer(201, {}),
                        now,
                    )
            ends = await asyncio.gather(
                Forgetting(PostgresStore(engines[0]), Unheard(), Records()).home_deleted(
                    event(HomeDeleted, home_id=str(home_id))
                ),
                Forgetting(PostgresStore(engines[1]), Unheard(), Records()).account_deleted(
                    event(AccountDeleted, account_id=str(account_id))
                ),
                return_exceptions=True,
            )
            assert ends == [None, None]
            assert await kept_for(cloud, "home_id", home_id) == NOTHING
    finally:
        for each in engines:
            await each.dispose()


async def answers_against_their_keys(
    engine: AsyncEngine, home_id: UUID, accounts: list[UUID]
) -> list[tuple[UUID, UUID, UUID]]:
    """Devices in the home, each shown by a first answer of one of ``accounts``, stored in the
    reverse order of the answers' primary keys: read as they are stored, they come largest key
    first. Each answer's account, key and device, smallest key first."""
    now = datetime.now(UTC)
    keys = sorted(((account, uuid.uuid4()) for account in accounts), reverse=True)
    shown = []
    async with PostgresStore(engine).transaction() as store:
        for account_id, key in keys:
            device = Device()
            await store.add_device(
                Held(device.id, home_id, now, None, "Robot", 1),
                DeviceKey(device.thumbprint, device.jwk),
            )
            await store.add_first_answer(
                account_id,
                IdempotencyKey(key, b"what it asked"),
                home_id,
                device.id,
                Answer(201, {}),
                now,
            )
            shown.append((account_id, key, device.id))
    return sorted(shown)


async def locked_now(connection: Any, statement: str, **values: Any) -> bool:
    """Whether ``statement``, a SELECT ... FOR UPDATE NOWAIT, got its row: not if another
    transaction holds it."""
    try:
        async with connection.begin_nested():
            await connection.execute(text(statement), values)
    except DBAPIError as error:
        assert "could not obtain lock" in str(error)
        return False
    return True


@pytest.mark.parametrize("gone", ["home", "member", "account"])
async def test_forgetting_takes_its_rows_in_the_order_of_their_keys(
    cloud, engine, gone: str
) -> None:
    home_id, account_id = uuid.uuid7(), uuid.uuid7()
    # A home's answers are many people's: their keys then name accounts first.
    accounts = [uuid.uuid4() if gone == "home" else account_id for _ in range(SHARED)]
    shown = await answers_against_their_keys(engine, home_id, accounts)
    (_, smallest, _), (_, largest, _) = shown[0], shown[-1]
    answer = "SELECT 1 FROM devices.idempotency_keys WHERE key = :key FOR UPDATE NOWAIT"
    elsewhere = create_engine(cloud.database, cloud.settings.database, FORGETTING)
    try:
        async with engine.connect() as holder:
            await holder.begin()
            # Something holds the answer with the largest key...
            assert await locked_now(holder, answer, key=largest)
            forgetting = asyncio.create_task(
                forget(
                    Forgetting(PostgresStore(elsewhere), Unheard(), Records()),
                    gone,
                    home_id,
                    account_id,
                )
            )

            async def stalled() -> bool:
                return await waiting(engine)

            await until(stalled)
            # ...so the forgetting, waiting for it, holds every one before it.
            assert not await locked_now(holder, answer, key=smallest)
            await holder.rollback()
        await asyncio.wait_for(forgetting, 5)
    finally:
        await elsewhere.dispose()
    [[left]] = await cloud.sql("SELECT count(*) FROM devices.idempotency_keys")
    assert left == 0


async def test_a_home_s_forgetting_takes_the_answers_before_the_devices(cloud, engine) -> None:
    home_id = uuid.uuid7()
    [(_, key, device_id)] = await answers_against_their_keys(engine, home_id, [uuid.uuid7()])
    elsewhere = create_engine(cloud.database, cloud.settings.database, FORGETTING)
    try:
        async with engine.connect() as holder:
            await holder.begin()
            answer = "SELECT 1 FROM devices.idempotency_keys WHERE key = :key FOR UPDATE NOWAIT"
            assert await locked_now(holder, answer, key=key)
            deleted = event(HomeDeleted, home_id=str(home_id))
            forgetting = asyncio.create_task(
                Forgetting(PostgresStore(elsewhere), Unheard(), Records()).home_deleted(deleted)
            )

            async def stalled() -> bool:
                return await waiting(engine)

            await until(stalled)
            # Waiting for the answer, it holds no device yet.
            device = "SELECT 1 FROM devices.devices WHERE id = :device FOR UPDATE NOWAIT"
            assert await locked_now(holder, device, device=device_id)
            await holder.rollback()
        await asyncio.wait_for(forgetting, 5)
    finally:
        await elsewhere.dispose()
    assert await kept_for(cloud, "home_id", home_id) == NOTHING


async def test_a_removal_from_another_home_leaves_what_shows_the_device(cloud, engine) -> None:
    home_id = uuid.uuid7()
    [(_, _, device_id)] = await answers_against_their_keys(engine, home_id, [uuid.uuid7()])
    async with PostgresStore(engine).transaction() as store:
        assert not await store.remove_device(uuid.uuid7(), device_id)
    assert await kept_for(cloud, "home_id", home_id) == {
        "devices": 1,
        "challenges": 0,
        "idempotency_keys": 1,
    }

# SPDX-License-Identifier: MIT
"""Dropping in, as the app asks for it and a robot of the cloud link 3.15 takes it (the app API
1.17, Dropping in; the cloud link 3.15, Drop In and Ending; docs/decisions/0021-livekit-rooms.md):
each answer, each problem in the app API's order, each end that the protocols list, the
records, read, deleted, and deleted at once as the app API 1.20 adds, and the examples whole,
with rooms kept in memory (tests/rooms.py), which the tests say who joined."""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from app_api import Cloud, Family, bearer, conforms, once, problem
from device import Device
from drop_in_rows import added, asking, ends_written
from examples import steps
from link import Link, linked, served, token
from outage import Outage
from redis.exceptions import MaxConnectionsError, ResponseError
from rooms import URL, Rooms
from sqlalchemy import text

from ai_cloud.accounts.api import MemberRemoved, SessionEnded
from ai_cloud.devices.adapters.redis import REQUESTS, RedisRelay
from ai_cloud.devices.api import RELAY_RATE_PREFIX, EndReason, Reply
from ai_cloud.devices.service.links import Session
from ai_cloud.drop_ins.adapters.accounts import AccountsPeople
from ai_cloud.drop_ins.adapters.postgres import PostgresStore, PostgresTransaction
from ai_cloud.drop_ins.api import DropIns
from ai_cloud.drop_ins.service import Endings
from ai_cloud.shared.app_api import PAGE_SIZE_MAX
from ai_cloud.shared.database import DatabaseUnreachable, create_engine
from ai_cloud.shared.events import Event
from ai_cloud.shared.rates import RatesUnavailable, RedisRateLimiter

pytestmark = pytest.mark.anyio

ROBOT = {"kind": "robot", "model": "concept-v0", "software": "0.6.3"}
# The hello of a robot that takes Drop Ins: of 3.15, its setting on, and the privacy class
# allowed, which a Drop In needs (ADR-0027, decision 5).
TAKES = {
    "protocol": "3.15",
    "device": ROBOT,
    "drop_in": {"on": True},
    "allowed_classes": ["informational", "physical", "privacy"],
}
# Short times, so that what waits for them is quick: the requests wait 3 seconds for the
# device, and each session is checked five times a second.
QUICK = {
    "devices": {
        "device_answer_timeout": 3,
        "link": {"check_interval": 0.2, "presence_ttl": 2, "close_timeout": 1},
    },
    "drop_ins": {"join_poll_interval": 0.05},
}


async def ready(
    make_cloud: Any, *, on: bool = True, **changes: Any
) -> tuple[Cloud, Family, Device]:
    """A cloud with ``changes`` to QUICK, a family, and a robot in its home; the service's
    switch turned ``on``."""
    cloud = await make_cloud(**(QUICK | changes))
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    await turned(cloud, on)
    return cloud, family, device


async def turned(cloud: Cloud, on: bool) -> None:
    """The service's switch of Drop In, as an operator's ``ai-cloud drop-in`` turns it."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        await DropIns(engine, rooms=None).turn(on)
    finally:
        await engine.dispose()


def start(
    cloud: Cloud, tokens: dict[str, Any], family: Family, device_id: Any, key: str | None = None
) -> asyncio.Task[httpx2.Response]:
    """The app's request to drop in on ``device_id``, under way."""
    request = cloud.http.post(
        f"{family.path}/drop-ins", json={"device_id": str(device_id)}, headers=once(tokens, key)
    )
    return asyncio.create_task(request)


async def end(cloud: Cloud, tokens: dict[str, Any], family: Family, drop_in: str) -> Any:
    return await cloud.http.post(f"{family.path}/drop-ins/{drop_in}:end", headers=bearer(tokens))


async def opened(link: Link) -> dict[str, Any]:
    """The conversation.start that the device hears next."""
    heard = await link.hear()
    assert heard["type"] == "conversation.start", heard
    return heard


def joins(rooms: Rooms, heard: dict[str, Any], device: Device) -> str:
    """The device joins the room that ``heard`` opens, as LiveKit then tells the cloud; the
    room."""
    room = heard["conversation"]
    rooms.present.add((room, f"device-{device.id}"))
    return room


async def live(
    cloud: Cloud, rooms: Rooms, link: Link, family: Family, device: Device, tokens: Any = None
) -> dict[str, Any]:
    """A Drop In under way on ``device``, by the person of ``tokens``, the member if none."""
    starting = start(cloud, tokens or family.member, family, device.id)
    joins(rooms, await opened(link), device)
    answer = await starting
    assert answer.status_code == 201, answer.text
    return conforms(answer, "drop_in")


async def ended(link: Link, room: str, reason: str) -> None:
    """The device hears the cloud's end of ``room``, for ``reason``."""
    heard = await link.hear()
    assert heard["type"] == "conversation.end", heard
    assert (heard["conversation"], heard["reason"]) == (room, reason)


async def until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not await condition():
            await asyncio.sleep(0.02)


async def kept(cloud: Cloud) -> int:
    """How many Drop Ins the cloud keeps, whether a device took them or not."""
    [[count]] = await cloud.sql("SELECT count(*) FROM drop_ins.drop_ins")
    return count


async def records(cloud: Cloud) -> int:
    """How many Drop Ins the cloud keeps that a device took: its records."""
    taken = "SELECT count(*) FROM drop_ins.drop_ins WHERE start_time IS NOT NULL"
    [[count]] = await cloud.sql(taken)
    return count


async def reason(cloud: Cloud, drop_in: str) -> str | None:
    """Why ``drop_in`` ended, as the cloud keeps it."""
    [[why]] = await cloud.sql(
        "SELECT end_reason FROM drop_ins.drop_ins WHERE id = :id", id=uuid.UUID(drop_in)
    )
    return why


async def waiting(cloud: Cloud, name: str = "ai-cloud api") -> bool:
    """Whether a connection named ``name``, the api's if none, waits for a lock in
    PostgreSQL."""
    [[count]] = await cloud.sql(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE application_name = :name AND wait_event_type = 'Lock'",
        name=name,
    )
    return count > 0


# Starting one, and ending it.


async def test_a_person_drops_in_and_hangs_up(make_cloud) -> None:
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    member = family.ids["member"]
    names = {
        each["id"]: each["display_name"] for each in await cloud.members(family.owner, family.home)
    }
    key = f'"{uuid.uuid7()}"'
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        starting = start(cloud, family.member, family, device.id, key)
        heard = await opened(link)
        room = heard["conversation"]
        # The device's own way into the room, and the one person whom it lets hear it.
        assert heard == {
            "type": "conversation.start",
            "seq": 1,
            "conversation": room,
            "listen": True,
            "media": {"livekit": {"url": URL, "token": f"{room}.device-{device.id}"}},
            "drop_in": {"identity": f"person-{member}", "name": names[member]},
        }
        assert rooms.opened == [room]
        # The cloud answers once the device has joined.
        await asyncio.sleep(0.2)
        assert not starting.done()
        joins(rooms, heard, device)
        answer = await starting
        assert answer.status_code == 201, answer.text
        assert answer.headers["cache-control"] == "no-store"
        body = conforms(answer, "drop_in")
        assert (body["id"], body["device_id"]) == (room, str(device.id))
        assert (body["member_id"], body["display_name"]) == (member, names[member])
        assert "end_time" not in body and "end_reason" not in body
        assert body["media"] == {"livekit": {"url": URL, "token": f"{room}.person-{member}"}}
        # Each token names its room and its identity, and no one's name.
        assert rooms.tokens == [(room, f"device-{device.id}"), (room, f"person-{member}")]
        # A retry gets the same Drop In, with a token made again, since the cloud keeps none.
        again = await start(cloud, family.member, family, device.id, key)
        assert again.status_code == 201, again.text
        assert conforms(again, "drop_in") == body
        assert len(rooms.tokens) == 3
        # The key, with another request.
        problem(await start(cloud, family.member, family, uuid.uuid7(), key), 422)
        # The person hangs up.
        hung_up = await end(cloud, family.member, family, room)
        assert hung_up.status_code == 200, hung_up.text
        assert hung_up.headers["cache-control"] == "no-store"
        record = conforms(hung_up, "drop_in")
        assert record.pop("end_reason") == "user"
        assert record.pop("end_time") >= record["start_time"]
        assert record == {name: value for name, value in body.items() if name != "media"}
        # The device's session ends it on the cloud link, as the cloud's check finds it.
        await ended(link, room, "user")
        # One that has ended answers as it is, and a retry gets it without media.
        record = conforms(await end(cloud, family.owner, family, room), "drop_in")
        assert record["end_reason"] == "user"
        again = await start(cloud, family.member, family, device.id, key)
        assert again.status_code == 201, again.text
        assert conforms(again, "drop_in") == record
        # The device takes another.
        assert (await live(cloud, rooms, link, family, device))["id"] != room


async def test_an_end_that_another_came_before_answers_as_the_first_ended(make_cloud) -> None:
    """The first end written stands, and the answer reads the Drop In again after its own
    end: with the end that came first (the app API 1.17, Dropping in, Ending one)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        room = (await live(cloud, rooms, link, family, device))["id"]
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                # The device's own end, written and not committed yet...
                await holder.execute(
                    text(
                        "UPDATE drop_ins.drop_ins SET end_time = now(), end_reason = 'no_person'"
                        " WHERE id = :id"
                    ),
                    {"id": uuid.UUID(room)},
                )
                ending = asyncio.create_task(end(cloud, family.member, family, room))

                async def stalled() -> bool:
                    return await waiting(cloud)

                # ...for which the person's end waits.
                await until(stalled)
                await holder.commit()
            answer = await ending
        finally:
            await engine.dispose()
        assert answer.status_code == 200, answer.text
        record = conforms(answer, "drop_in")
        assert record["end_reason"] == "no_person"
        assert record["end_time"] >= record["start_time"]


async def test_a_drop_in_is_ended_by_who_may_and_found_by_no_one_else(make_cloud) -> None:
    """By the person who dropped in and the owner; anyone else, another member too, and any
    Drop In of another home or none, answers 404 (SEC-6; the app API 1.18)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        drop_in = await live(cloud, rooms, link, family, device, family.member)
        room = drop_in["id"]
        problem(await end(cloud, family.second, family, room), 404)
        problem(await end(cloud, family.outsider, family, room), 404)
        problem(await end(cloud, family.owner, family, str(uuid.uuid7())), 404)
        elsewhere = await cloud.create_home(family.outsider, name="Nhà khác")
        nowhere = await cloud.http.post(
            f"/app/v1/homes/{elsewhere['id']}/drop-ins/{room}:end", headers=bearer(family.outsider)
        )
        problem(nowhere, 404)
        problem(await cloud.http.post(f"{family.path}/drop-ins/{room}:end"), 401)
        answer = await end(cloud, family.owner, family, room)
        assert answer.status_code == 200, answer.text
        assert conforms(answer, "drop_in")["end_reason"] == "user"
        await ended(link, room, "user")


async def test_each_problem_comes_in_the_app_api_order(make_cloud) -> None:
    """Not found, drop_in_unavailable, drop_in_not_allowed, device_busy, device_not_connected,
    and then the device's answer; none of them leaves a record (the app API 1.17, Dropping
    in)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, on=False, rooms=rooms)
    path = f"{family.path}/drop-ins"
    problem(await cloud.http.post(path, json={"device_id": str(device.id)}), 401)
    problem(await start(cloud, family.outsider, family, device.id), 404)
    problem(await start(cloud, family.member, family, uuid.uuid7()), 404)
    problem(await cloud.http.post(path, json={}, headers=once(family.member)), 400)
    unkeyed = {"device_id": str(device.id)}
    problem(await cloud.http.post(path, json=unkeyed, headers=bearer(family.member)), 400)
    # The service's switch is off, as it starts.
    problem(await start(cloud, family.member, family, device.id), 409, "drop_in_unavailable")
    await turned(cloud, True)
    # Before any hello, the cloud knows of no Drop In that the device takes.
    problem(await start(cloud, family.member, family, device.id), 409, "drop_in_unavailable")
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**(TAKES | {"protocol": "3.14"}))
            problem(
                await start(cloud, family.member, family, device.id), 409, "drop_in_unavailable"
            )
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**(TAKES | {"allowed_classes": ["informational", "physical"]}))
            problem(
                await start(cloud, family.member, family, device.id), 409, "drop_in_not_allowed"
            )
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES)
            # Each refusal of the device, as the app API names it.
            refusals = [
                ("not_allowed", 409, "drop_in_not_allowed"),
                ("busy", 409, "device_busy"),
                ("not_supported", 409, "drop_in_unavailable"),
                ("internal", 502, None),
            ]
            refused = []
            for seq, (code, status, typed) in enumerate(refusals, start=1):
                starting = start(cloud, family.member, family, device.id)
                heard = await opened(link)
                refused.append(heard["conversation"])
                refusal = {"type": "error", "seq": seq, "reply_to": heard["seq"], "code": code}
                await link.say(refusal | {"message": "no"})
                problem(await starting, status, typed)
            assert await records(cloud) == 0
            # Each refused one's room closes, as its end's event says.
            assert set(refused) <= set(await ends_written(cloud))
            # Neither a join nor a refusal in time: the cloud ends it, and says so.
            key = f'"{uuid.uuid7()}"'
            starting = start(cloud, family.member, family, device.id, key)
            heard = await opened(link)
            problem(await starting, 504)
            await ended(link, heard["conversation"], "error")
            # That one was no Drop In of the app's: a retry with its key asks again.
            starting = start(cloud, family.member, family, device.id, key)
            again = await opened(link)
            assert again["conversation"] != heard["conversation"]
            seq = len(refusals) + 1
            refusal = {"type": "error", "seq": seq, "reply_to": again["seq"], "code": "busy"}
            await link.say(refusal | {"message": "no"})
            problem(await starting, 409, "device_busy")
            # Another person's, under way.
            room = (await live(cloud, rooms, link, family, device, family.owner))["id"]
            problem(await start(cloud, family.member, family, device.id), 409, "device_busy")
            assert (await end(cloud, family.owner, family, room)).status_code == 200
            await ended(link, room, "user")

        async def disconnected() -> bool:
            response = await cloud.http.get(
                f"{family.path}/devices/{device.id}", headers=bearer(family.owner)
            )
            return conforms(response, "device")["connected"] is False

        await until(disconnected)
        problem(await start(cloud, family.member, family, device.id), 409, "device_not_connected")
        # The device's own setting, turned off there.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**(TAKES | {"drop_in": {"on": False}}))
            problem(
                await start(cloud, family.member, family, device.id), 409, "drop_in_not_allowed"
            )
    assert await records(cloud) == 1  # the owner's, which the device took


async def test_a_drop_in_past_its_rates_reaches_nothing_and_keeps_no_answer(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past a rate of the requests relayed, 429 with Retry-After, after device_busy and before
    the device is asked, and 503 while the rates cannot count: the request leaves no Drop In,
    and its Idempotency-Key keeps no answer, so that the same request later is a new one (the
    app API 1.22, How often a device is asked; docs/decisions/0027-rates-without-redis.md)."""
    rooms = Rooms()
    devices = QUICK["devices"] | {"relay_rate": {"limit": 1, "period": 60}}
    cloud, family, device = await ready(make_cloud, rooms=rooms, devices=devices)
    key = f'"{uuid.uuid7()}"'

    async def kept() -> int:
        [[count]] = await cloud.sql("SELECT count(*) FROM drop_ins.drop_ins")
        return count

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        # The member's one, and then the owner's, under way.
        room = (await live(cloud, rooms, link, family, device))["id"]
        assert (await end(cloud, family.member, family, room)).status_code == 200
        await ended(link, room, "user")
        room = (await live(cloud, rooms, link, family, device, family.owner))["id"]
        problem(await start(cloud, family.member, family, device.id), 409, "device_busy")
        assert (await end(cloud, family.owner, family, room)).status_code == 200
        await ended(link, room, "user")
        refused = await start(cloud, family.member, family, device.id, key)
        problem(refused, 429)
        assert 0 < int(refused.headers["retry-after"]) <= 60
        assert await kept() == 2
        with monkeypatch.context() as patched:

            async def uncounted(*_: Any) -> float:
                raise RatesUnavailable("the rates cannot be counted now")

            patched.setattr(RedisRateLimiter, "wait", uncounted)
            refused = await start(cloud, family.member, family, device.id, key)
            problem(refused, 503)
            assert "retry-after" not in refused.headers
        assert await kept() == 2
        # Once the member's rate has room, the same request is a new one, and the device hears
        # it first.
        await cloud.redis("DEL", *await cloud.redis("KEYS", RELAY_RATE_PREFIX + "*"))
        starting = start(cloud, family.member, family, device.id, key)
        heard = await opened(link)
        joins(rooms, heard, device)
        answer = await starting
        assert answer.status_code == 201, answer.text
        assert conforms(answer, "drop_in")["id"] == heard["conversation"]


async def listening(cloud: Cloud) -> bool:
    """Whether a replica hears the requests relayed to the devices."""
    [_, subscribers] = await cloud.redis("PUBSUB", "NUMSUB", REQUESTS)
    return subscribers > 0


async def test_while_redis_cannot_be_reached_a_drop_in_answers_503_and_keeps_nothing(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis really gone, as the cloud reads the device's presence, or once the room is open,
    as it would ask the device to join; or too busy to take the request: 503 with no
    Retry-After, as while the rates cannot count. The request leaves no Drop In, its
    Idempotency-Key keeps no answer, and what Redis did not carry counts for no rate once
    Redis can give it back, so that the same request later is a new one
    (docs/decisions/0027-rates-without-redis.md)."""
    outage = Outage(monkeypatch)
    rooms = Rooms()
    # Longer than Redis gone costs a request: a connection where nothing listens is refused
    # after about 2 s on Windows (measured 2026-12-25), once for each call to Redis. The
    # device's presence outlives that, and the request's wait for the device too.
    checks = QUICK["devices"]["link"] | {"presence_ttl": 30}
    devices = QUICK["devices"] | {
        "relay_rate": {"limit": 1, "period": 60},
        "device_answer_timeout": 10,
        "link": checks,
    }
    cloud, family, device = await ready(make_cloud, rooms=rooms, devices=devices)
    key = f'"{uuid.uuid7()}"'
    opening = rooms.open_room

    async def opened_then_cut(room: str) -> None:
        await opening(room)
        await outage.cut()

    async def full(*_: Any) -> None:
        raise MaxConnectionsError("Too many connections")

    async def refused() -> None:
        try:
            answer = await start(cloud, family.member, family, device.id, key)
        finally:
            await outage.mend()
        problem(answer, 503)
        assert "retry-after" not in answer.headers
        assert await kept(cloud) == 0

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        await outage.cut()
        await refused()
        with monkeypatch.context() as patched:
            patched.setattr(rooms, "open_room", opened_then_cut)
            await refused()
        # The count that the rates could not give back while Redis was gone, gone.
        await cloud.redis("DEL", *await cloud.redis("KEYS", RELAY_RATE_PREFIX + "*"))
        with monkeypatch.context() as patched:
            patched.setattr(RedisRelay, "ask", full)
            await refused()
        await until(lambda: listening(cloud))
        starting = start(cloud, family.member, family, device.id, key)
        heard = await opened(link)
        joins(rooms, heard, device)
        answer = await starting
        assert answer.status_code == 201, answer.text
        assert conforms(answer, "drop_in")["id"] == heard["conversation"]


async def test_what_the_device_was_not_asked_counts_for_no_rate(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Drop In whose room LiveKit did not open in time, or that the device's session
    refused unsent, as busy, counts for no rate: the device was not asked (the app API 1.22,
    How often a device is asked)."""
    rooms = Rooms(silent=True)
    devices = QUICK["devices"] | {"relay_rate": {"limit": 1, "period": 60}}
    cloud, family, device = await ready(make_cloud, rooms=rooms, devices=devices)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        problem(await start(cloud, family.member, family, device.id), 504)
        rooms.silent = False
        with monkeypatch.context() as patched:
            patched.setattr(Session, "ask", lambda *_: Reply.BUSY)
            problem(await start(cloud, family.member, family, device.id), 409, "device_busy")
        # The member's one share, whole still.
        room = (await live(cloud, rooms, link, family, device))["id"]
        assert (await end(cloud, family.member, family, room)).status_code == 200
        await ended(link, room, "user")
        over = await start(cloud, family.member, family, device.id)
        problem(over, 429)
        assert 0 < int(over.headers["retry-after"]) <= 60


async def test_a_cloud_that_names_no_livekit_server_offers_no_drop_in(make_cloud) -> None:
    cloud, family, device = await ready(make_cloud, livekit={"url": "", "api_url": ""})
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        problem(await start(cloud, family.member, family, device.id), 409, "drop_in_unavailable")
        response = await cloud.http.get(
            f"{family.path}/devices/{device.id}", headers=bearer(family.owner)
        )
        assert "drop_in" not in conforms(response, "device")
    assert await kept(cloud) == 0


# While the cloud waits for the device to join.


async def test_a_drop_in_is_no_one_s_until_its_device_joins(make_cloud) -> None:
    """A retry with its key answers 409, as the first request still runs, and no one finds
    it, to end it least of all (the app API 1.17, Dropping in; Conventions,
    Idempotency-Key)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    key = f'"{uuid.uuid7()}"'
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        starting = start(cloud, family.member, family, device.id, key)
        heard = await opened(link)
        problem(await start(cloud, family.member, family, device.id, key), 409)
        problem(await end(cloud, family.second, family, heard["conversation"]), 404)
        joins(rooms, heard, device)
        answer = await starting
        assert answer.status_code == 201, answer.text
        assert conforms(answer, "drop_in")["id"] == heard["conversation"]


async def test_a_request_that_fails_leaves_no_drop_in_waiting(make_cloud) -> None:
    """A room that LiveKit cannot open fails the request, which ends its Drop In at once:
    the device takes the next, with no sweep."""
    rooms = Rooms(down=True)
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        with pytest.raises(ConnectionError, match="LiveKit cannot be reached"):
            await start(cloud, family.member, family, device.id)
        rooms.down = False
        await live(cloud, rooms, link, family, device)
    assert await records(cloud) == 1


@pytest.mark.parametrize("failing", ["the person's check", "the rates", "LiveKit"])
async def test_a_start_that_failed_before_it_asked_its_device_is_made_by_its_retry(
    make_cloud, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Whatever fails once the Drop In is stored: the cloud keeps no 5xx as a change's first
    answer, so that the same request with the same key opens another, which its device hears
    first (the app API 1.24, Errors, A cloud that cannot serve)."""
    rooms = Rooms(down=failing == "LiveKit")
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    key = f'"{uuid.uuid7()}"'
    principal, checks = AccountsPeople.principal, 0

    async def checked(people: AccountsPeople, access_token: str) -> Any:
        nonlocal checks
        checks += 1
        if checks == 2:
            raise DatabaseUnreachable("PostgreSQL could not serve a statement")
        return await principal(people, access_token)

    async def refused(*_: Any) -> float:
        raise ResponseError("NOPERM this user has no permissions to run the 'evalsha' command")

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        with monkeypatch.context() as patched:
            if failing == "the person's check":
                patched.setattr(AccountsPeople, "principal", checked)
                problem(await start(cloud, family.member, family, device.id, key), 503)
                assert checks == 2
            else:
                if failing == "the rates":
                    patched.setattr(RedisRateLimiter, "wait", refused)
                with pytest.raises((ResponseError, ConnectionError)):
                    await start(cloud, family.member, family, device.id, key)
        rooms.down = False
        starting = start(cloud, family.member, family, device.id, key)
        heard = await opened(link)
        joins(rooms, heard, device)
        answer = await starting
        assert answer.status_code == 201, answer.text
        assert conforms(answer, "drop_in")["id"] == heard["conversation"]
        assert "media" in answer.json()


async def test_a_room_that_livekit_does_not_open_in_time_answers_504(make_cloud) -> None:
    """device_answer_timeout counts LiveKit's calls too, the room's opening first, which
    LiveKit's client tries again in LiveKit Cloud's other regions: the request answers in
    time, as a gateway that timed out (RFC 9110, 15.6.5), and the device hears of no Drop In
    (docs/decisions/0021-livekit-rooms.md)."""
    rooms = Rooms(silent=True)
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    timeout = cloud.settings.devices.device_answer_timeout
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        async with asyncio.timeout(timeout + 1):
            problem(await start(cloud, family.member, family, device.id), 504)
        rooms.silent = False
        # What the device hears next is the next Drop In.
        await live(cloud, rooms, link, family, device)
    assert await records(cloud) == 1


async def test_the_switch_turned_off_ends_every_drop_in_not_allowed(make_cloud) -> None:
    """One that the device has not joined yet answers as the request would answer now, 409
    drop_in_unavailable, and leaves no record; one under way keeps its record. While the
    switch is off, an end answers 409 too, after the roles' problems, and a retry with the
    first request's key gets its answer, as the Drop In is now: ended, with no media (the app
    API 1.17, Conventions and Dropping in; the cloud link 3.15, Ending;
    docs/decisions/0021-livekit-rooms.md)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        starting = start(cloud, family.member, family, device.id)
        heard = await opened(link)
        await turned(cloud, False)
        problem(await starting, 409, "drop_in_unavailable")
        await ended(link, heard["conversation"], "not_allowed")
        await turned(cloud, True)
        key = f'"{uuid.uuid7()}"'
        starting = start(cloud, family.member, family, device.id, key)
        room = joins(rooms, await opened(link), device)
        first = await starting
        assert first.status_code == 201, first.text
        await turned(cloud, False)
        await ended(link, room, "not_allowed")
        assert await reason(cloud, room) == "not_allowed"
        problem(await end(cloud, family.member, family, room), 409, "drop_in_unavailable")
        problem(await end(cloud, family.member, family, str(uuid.uuid7())), 404)
        again = await start(cloud, family.member, family, device.id, key)
        assert again.status_code == 201, again.text
        record = conforms(again, "drop_in")
        assert (record["id"], record["end_reason"]) == (room, "not_allowed")
        assert "media" not in record
        problem(await start(cloud, family.member, family, device.id), 409, "drop_in_unavailable")
    assert await records(cloud) == 1


async def test_a_start_waits_for_a_turn_under_way_and_reads_what_it_turned(make_cloud) -> None:
    """A turn off that has written the switch, and not committed, holds it: a start waits,
    then reads the switch off, and leaves no Drop In (the app API 1.17, Dropping in;
    docs/decisions/0020-drop-in.md, decision 3)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud holder")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                # A turn off, written and not committed yet...
                turning = PostgresTransaction(holder)
                await turning.turn(False, datetime.now(UTC))
                assert await turning.end_all(EndReason.NOT_ALLOWED, datetime.now(UTC)) == 0
                starting = start(cloud, family.member, family, device.id)

                async def stalled() -> bool:
                    return await waiting(cloud)

                # ...for which the start waits.
                await until(stalled)
                await holder.commit()
            problem(await starting, 409, "drop_in_unavailable")
        finally:
            await engine.dispose()
    assert await kept(cloud) == 0


async def test_a_turn_off_waits_for_a_start_under_way_and_ends_its_drop_in(make_cloud) -> None:
    """A start holds the switch from its read until it stores its Drop In: a turn off waits
    for it, then ends that Drop In too, which answers as one that a turn ended while the
    cloud waited for the device. Read without the lock, the switch let the start store its
    Drop In once the turn had ended every other, and nothing ended it (the app API 1.17,
    Dropping in: "Turning it off ends each Drop In under way")."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud holder")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                # Another Drop In on the device, added and not committed yet, for which the
                # start waits as it adds its own, holding the switch...
                assert await PostgresTransaction(holder).add(*asking(device.id))
                starting = start(cloud, family.member, family, device.id)

                async def stalled() -> bool:
                    return await waiting(cloud)

                await until(stalled)
                # ...for which the turn waits in turn.
                turning = asyncio.create_task(turned(cloud, False))

                async def turn_stalled() -> bool:
                    return await waiting(cloud, "ai-cloud tests")

                await until(turn_stalled)
                await holder.rollback()
            await turning
            problem(await starting, 409, "drop_in_unavailable")
        finally:
            await engine.dispose()
    [[unended]] = await cloud.sql("SELECT count(*) FROM drop_ins.drop_ins WHERE end_time IS NULL")
    assert unended == 0
    assert await records(cloud) == 0


async def test_a_start_waits_behind_a_turn_off_that_waits(make_cloud) -> None:
    """A turn off that waits for a start under way holds the starts that come after it: they
    wait behind it, then read the switch off, so that starts that keep coming cannot keep a
    turn off waiting. Under a row's FOR SHARE, each new start's share of the switch passed the
    turn that waited for it (docs/decisions/0020-drop-in.md, decision 3; the review of #86)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud holder")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                # A start under way, holding the switch...
                assert await PostgresTransaction(holder).switch(lock=True)
                # ...for which a turn off waits...
                turning = asyncio.create_task(turned(cloud, False))

                async def turn_stalled() -> bool:
                    return await waiting(cloud, "ai-cloud tests")

                await until(turn_stalled)
                # ...and behind which a new start waits in turn.
                starting = start(cloud, family.member, family, device.id)

                async def stalled() -> bool:
                    return await waiting(cloud)

                await until(stalled)
                await holder.rollback()
            await turning
            problem(await starting, 409, "drop_in_unavailable")
        finally:
            await engine.dispose()
    assert await kept(cloud) == 0


async def test_a_start_shares_the_switch_with_others(make_cloud) -> None:
    """The lock of a start's read lets other starts read: a Drop In goes on while another
    transaction holds the switch so."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud holder")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                assert await PostgresTransaction(holder).switch(lock=True)
                async with asyncio.timeout(5):
                    await live(cloud, rooms, link, family, device)
                await holder.rollback()
        finally:
            await engine.dispose()


# The device's ends.


async def test_a_device_ends_a_drop_in_for_its_own_reason(make_cloud) -> None:
    """Once under way, or before the cloud saw it join, which it took then: a record of its
    reason either way (the cloud link 3.15, Ending)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        room = (await live(cloud, rooms, link, family, device))["id"]
        said = {"type": "conversation.end", "seq": 1, "conversation": room}
        await link.say(said | {"reason": "no_person"})

        async def recorded() -> bool:
            return await reason(cloud, room) == "no_person"

        await until(recorded)
        # It answers as it is.
        record = conforms(await end(cloud, family.member, family, room), "drop_in")
        assert record["end_reason"] == "no_person"
        # Ended before the cloud saw it join: it took it.
        starting = start(cloud, family.member, family, device.id)
        heard = await opened(link)
        said = {"type": "conversation.end", "seq": 2, "conversation": heard["conversation"]}
        await link.say(said | {"reason": "muted"})
        answer = await starting
        assert answer.status_code == 201, answer.text
        body = conforms(answer, "drop_in")
        assert body["end_reason"] == "muted" and "media" not in body
        assert body["start_time"] <= body["end_time"]
    assert await records(cloud) == 2


@pytest.mark.parametrize("named", [False, True], ids=["relayed", "named by a new hello"])
async def test_a_removed_device_ends_its_drop_in_not_allowed_before_its_bye(
    make_cloud, named: bool
) -> None:
    """Its record stays with the home (the app API 1.17, Removing a device), however the
    session holds it: relayed to it, or named by the hello of a new one, which the cloud
    holds as a Drop In."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)

    async def removed(link: Link) -> None:
        answer = await cloud.http.delete(
            f"{family.path}/devices/{device.id}", headers=bearer(family.owner)
        )
        assert answer.status_code == 204
        await ended(link, room, "not_allowed")
        assert await link.hear() == {"type": "bye", "reason": "revoked"}

    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES)
            room = (await live(cloud, rooms, link, family, device))["id"]
            if not named:
                await removed(link)
        if named:
            async with linked(url, await token(cloud, device)) as link:
                await link.open(**TAKES, conversation=room)
                await removed(link)
    record = conforms(await end(cloud, family.owner, family, room), "drop_in")
    assert record["end_reason"] == "not_allowed"


# A device's hello: the conversation that it holds (the cloud link, The session, hello).


async def test_a_new_session_keeps_the_drop_in_that_its_hello_names(make_cloud) -> None:
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES)
            room = (await live(cloud, rooms, link, family, device))["id"]
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES, conversation=room)
            assert (await end(cloud, family.member, family, room)).status_code == 200
            await ended(link, room, "user")


async def test_a_new_session_ends_the_drop_in_that_its_hello_leaves_out(make_cloud) -> None:
    """The device ended it, and left its room, while its control channel was down: the cloud
    ends it too, and sends nothing for it."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES)
            room = (await live(cloud, rooms, link, family, device))["id"]
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES)
            await link.say({"type": "ping", "received": 0})
            assert (await link.hear())["type"] == "pong"
            record = conforms(await end(cloud, family.member, family, room), "drop_in")
            assert record["end_reason"] == "error"
            # The device takes another.
            await live(cloud, rooms, link, family, device)


@pytest.mark.parametrize("known", [False, True], ids=["unknown", "ended"])
async def test_a_hello_that_names_what_the_cloud_ended_is_told_why(make_cloud, known) -> None:
    """lost, for a conversation that the cloud no longer knows; otherwise the reason that it
    ended for."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url:
        room, reason = str(uuid.uuid7()), "lost"
        if known:
            async with linked(url, await token(cloud, device)) as link:
                await link.open(**TAKES)
                room = (await live(cloud, rooms, link, family, device))["id"]
            assert (await end(cloud, family.member, family, room)).status_code == 200
            reason = "user"
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**TAKES, conversation=room)
            await ended(link, room, reason)


# The accounts' ends: a person who leaves the home, is removed from it, or whose account goes,
# and a session of an app that ends (the app API 1.17, Dropping in: "until ... the person
# leaves the home, is removed from it, or the session of their app ends").


async def relayed(cloud: Cloud, written: int) -> None:
    """Hand Drop In's consumers the events that the accounts wrote after their first
    ``written``, as the worker does (tests/drop_ins/test_endings.py runs the worker)."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        endings = Endings(PostgresStore(engine))
        handlers = {
            MemberRemoved.TYPE: endings.member_removed,
            SessionEnded.TYPE: endings.session_ended,
        }
        for kind, data in (await cloud.events())[written:]:
            if kind in handlers:
                event = Event(uuid.uuid7(), "/accounts", kind, "", datetime.now(UTC), data)
                await handlers[kind](event)
    finally:
        await engine.dispose()


async def goes(cloud: Cloud, family: Family, how: str) -> None:
    """The member goes from the home as ``how`` says."""
    member = f"{family.path}/members/{family.ids['member']}"
    if how == "leaves":
        answer = await cloud.http.delete(member, headers=bearer(family.member))
    elif how == "is removed":
        answer = await cloud.http.delete(member, headers=bearer(family.owner))
    else:
        answer = await cloud.http.post(
            "/app/v1/account:delete",
            json={"id_token": await cloud.id_token("minh@example.com")},
            headers=bearer(family.member),
        )
    assert answer.status_code == 204, answer.text


@pytest.mark.parametrize("how", ["leaves", "is removed", "deletes their account"])
async def test_a_person_who_goes_from_the_home_ends_their_drop_in_and_its_record_stays(
    make_cloud, how
) -> None:
    """not_allowed, as the cloud link's reasons say of the person's place in the home. The
    record keeps their name then, since the records belong to the home: "they stay when the
    person leaves the home or is removed from it", until drop_in_retention; an account's
    deletion too, which removes its person "as if they had left" (the app API 1.17, Dropping
    in and Deleting an account; PRIV-4; docs/decisions/0022-drop-in-records.md, decision 4)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        drop_in = await live(cloud, rooms, link, family, device)
        written = len(await cloud.events())
        await goes(cloud, family, how)
        await relayed(cloud, written)
        await ended(link, drop_in["id"], "not_allowed")
    answer = await cloud.http.get(
        f"{family.path}/drop-ins/{drop_in['id']}", headers=bearer(family.owner)
    )
    assert answer.status_code == 200, answer.text
    record = conforms(answer, "drop_in")
    assert record.pop("end_reason") == "not_allowed"
    assert record.pop("end_time") >= record["start_time"]
    assert record == {name: value for name, value in drop_in.items() if name != "media"}


async def test_a_session_that_ends_ends_the_drop_ins_that_it_asked_for(make_cloud) -> None:
    """The person signs out of the app that dropped in: not_allowed, and the record stays."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        drop_in = await live(cloud, rooms, link, family, device)
        written = len(await cloud.events())
        revoked = await cloud.revoke(family.member["refresh_token"])
        assert revoked.status_code == 200, revoked.text
        await relayed(cloud, written)
        await ended(link, drop_in["id"], "not_allowed")
    assert await reason(cloud, drop_in["id"]) == "not_allowed"
    assert await records(cloud) == 1


@pytest.mark.parametrize(("how", "status"), [("signs out", 401), ("leaves", 404)])
async def test_an_end_of_the_accounts_while_the_cloud_waits_answers_as_the_request_would(
    make_cloud, how, status
) -> None:
    """401 once the session of the person's app has ended, and 404 once they have left the
    home, and no record (the app API 1.17, Dropping in: "While the cloud waits")."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        starting = start(cloud, family.member, family, device.id)
        heard = await opened(link)
        written = len(await cloud.events())
        if how == "signs out":
            revoked = await cloud.revoke(family.member["refresh_token"])
            assert revoked.status_code == 200, revoked.text
        else:
            await goes(cloud, family, how)
        await relayed(cloud, written)
        problem(await starting, status)
        await ended(link, heard["conversation"], "not_allowed")
    assert (await records(cloud), await reason(cloud, heard["conversation"])) == (
        0,
        "not_allowed",
    )


# The records: read, and deleted (the app API 1.17, Dropping in), one or all that have ended
# at once (1.20).


async def test_the_records_are_read_newest_first_by_who_may(make_cloud) -> None:
    """All of the home's by the owner, a member's own by the member, with those
    under way, and none that waits for its device; a page at a time. Anyone else, and any
    Drop In of none, answers 404 (SEC-6). While the service allows no Drop In, too."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    path = f"{family.path}/drop-ins"

    async def listed(tokens: dict[str, Any], query: str = "") -> dict[str, Any]:
        answer = await cloud.http.get(path + query, headers=bearer(tokens))
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "no-store"
        return conforms(answer, "drop_in_list")

    async def ids(tokens: dict[str, Any]) -> list[str]:
        return [each["id"] for each in (await listed(tokens))["drop_ins"]]

    async def read(tokens: dict[str, Any], drop_in: str) -> httpx2.Response:
        return await cloud.http.get(f"{path}/{drop_in}", headers=bearer(tokens))

    # Another home's, by the same person, which no one reads here.
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        elsewhere = await added(PostgresStore(engine), member_id=uuid.UUID(family.ids["member"]))
    finally:
        await engine.dispose()
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        made = []
        for tokens in (family.member, family.owner):
            drop_in = (await live(cloud, rooms, link, family, device, tokens))["id"]
            assert (await end(cloud, tokens, family, drop_in)).status_code == 200
            await ended(link, drop_in, "user")
            made.append(drop_in)
        members, owners = made
        # One that waits for its device is no one's yet.
        starting = start(cloud, family.member, family, device.id)
        heard = await opened(link)
        assert await ids(family.owner) == [owners, members]
        under_way = joins(rooms, heard, device)
        assert (await starting).status_code == 201
        newest_first = [under_way, owners, members]
        problem(await read(family.second, members), 404)
        for tokens in (family.owner,):
            page = await listed(tokens)
            assert ([each["id"] for each in page["drop_ins"]], page["next_page_token"]) == (
                newest_first,
                "",
            )
            assert "end_time" not in page["drop_ins"][0]
            assert [each["end_reason"] for each in page["drop_ins"][1:]] == ["user", "user"]
        assert await ids(family.member) == [under_way, members]
        # A page at a time.
        paged, page_token = [], ""
        for _ in newest_first:
            page = await listed(family.owner, f"?page_size=1&page_token={page_token}")
            paged += [each["id"] for each in page["drop_ins"]]
            page_token = page["next_page_token"]
        assert (paged, page_token) == (newest_first, "")
        for query in ("?page_size=0", f"?page_size={PAGE_SIZE_MAX + 1}", "?page_token=n*t"):
            problem(await cloud.http.get(path + query, headers=bearer(family.owner)), 400)
        problem(await cloud.http.get(path, headers=bearer(family.outsider)), 404)
        problem(await cloud.http.get(path), 401)
        # One at a time.
        one = await read(family.member, members)
        assert one.status_code == 200, one.text
        assert one.headers["cache-control"] == "no-store"
        assert conforms(one, "drop_in") == (await listed(family.member))["drop_ins"][1]
        problem(await read(family.member, owners), 404)
        problem(await read(family.outsider, members), 404)
        problem(await read(family.owner, str(uuid.uuid7())), 404)
        problem(await read(family.owner, str(elsewhere.id)), 404)
        problem(await read(family.owner, heard["conversation"] + "x"), 404)
        problem(await cloud.http.get(f"{path}/{members}"), 401)
        # While the service allows no Drop In.
        await turned(cloud, False)
        await ended(link, under_way, "not_allowed")
    page = await listed(family.owner)
    assert [each["end_reason"] for each in page["drop_ins"]] == ["not_allowed", "user", "user"]
    assert (await read(family.member, members)).status_code == 200


async def test_the_owner_alone_deletes_a_record(make_cloud) -> None:
    """Who else may read it is refused, 403 role_required, after who may not is told of no
    such Drop In, 404 (SEC-6). One under way ends first, user, as :end does, and its device
    hears why; a record deleted is found no more. While the service allows no Drop In, too
    (the app API 1.17, Dropping in; PRIV-4)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    path = f"{family.path}/drop-ins"

    async def deleted(tokens: dict[str, Any] | None, drop_in: str) -> httpx2.Response:
        headers = {} if tokens is None else bearer(tokens)
        return await cloud.http.delete(f"{path}/{drop_in}", headers=headers)

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        made = []
        for tokens in (family.member, family.owner):
            drop_in = (await live(cloud, rooms, link, family, device, tokens))["id"]
            assert (await end(cloud, tokens, family, drop_in)).status_code == 200
            await ended(link, drop_in, "user")
            made.append(drop_in)
        members, owners = made
        problem(await deleted(family.member, members), 403, "role_required")
        problem(await deleted(family.second, members), 404)
        problem(await deleted(family.member, owners), 404)
        problem(await deleted(family.outsider, members), 404)
        problem(await deleted(family.owner, str(uuid.uuid7())), 404)
        problem(await deleted(None, members), 401)
        answer = await deleted(family.owner, members)
        assert (answer.status_code, answer.content) == (204, b""), answer.text
        problem(await cloud.http.get(f"{path}/{members}", headers=bearer(family.owner)), 404)
        problem(await deleted(family.owner, members), 404)
        # One under way.
        under_way = (await live(cloud, rooms, link, family, device))["id"]
        written = await ends_written(cloud)
        assert (await deleted(family.owner, under_way)).status_code == 204
        await ended(link, under_way, "user")
        assert (await ends_written(cloud))[len(written) :] == [under_way]
        problem(await end(cloud, family.member, family, under_way), 404)
        # While the service allows no Drop In.
        await turned(cloud, False)
        assert (await deleted(family.owner, owners)).status_code == 204
    listed = await cloud.http.get(path, headers=bearer(family.owner))
    assert conforms(listed, "drop_in_list") == {"drop_ins": [], "next_page_token": ""}
    # What its device's session reads stays, as for a Drop In that it never took, until the
    # sweep forgets it.
    assert (await records(cloud), await kept(cloud)) == (0, 3)
    assert await reason(cloud, under_way) == "user"


async def test_a_record_that_another_deletion_took_first_is_not_found(make_cloud) -> None:
    """Two deletions of one record at once: the second, which holds it once the first is
    done, finds no record, 404, and deletes nothing more."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        drop_in = (await live(cloud, rooms, link, family, device))["id"]
        assert (await end(cloud, family.member, family, drop_in)).status_code == 200
        await ended(link, drop_in, "user")
        written = await ends_written(cloud)
        engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
        try:
            async with engine.connect() as holder:
                await holder.begin()
                # The first deletion, done and not committed yet...
                await holder.execute(
                    text("UPDATE drop_ins.drop_ins SET start_time = NULL WHERE id = :id"),
                    {"id": uuid.UUID(drop_in)},
                )
                deleting = asyncio.create_task(
                    cloud.http.delete(
                        f"{family.path}/drop-ins/{drop_in}", headers=bearer(family.owner)
                    )
                )

                async def stalled() -> bool:
                    return await waiting(cloud)

                # ...for which the second waits.
                await until(stalled)
                await holder.commit()
            answer = await deleting
        finally:
            await engine.dispose()
    problem(answer, 404)
    assert await ends_written(cloud) == written
    assert await reason(cloud, drop_in) == "user"


async def test_the_owner_alone_deletes_the_records_of_the_drop_ins_that_have_ended(
    make_cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """At once, with no body, the owner's and the members' alike, and no other home's: once
    they are deleted, the cloud answers, also when there is none, and a retry deletes nothing
    more. One under way goes on and keeps its record, and one that waits for its device stays
    as it is. A member is refused, 403 role_required, with records of their own too, after who
    is not in the home is told of none, 404 (SEC-6). While the service allows no Drop In, too
    (the app API 1.20, Dropping in; ai-platform's ADR-0030)."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    path = f"{family.path}/drop-ins"

    async def deleted(tokens: dict[str, Any] | None, home: str = family.path) -> httpx2.Response:
        headers = {} if tokens is None else bearer(tokens)
        return await cloud.http.post(f"{home}/drop-ins:deleteEnded", headers=headers)

    async def deletes() -> None:
        answer = await deleted(family.owner)
        assert (answer.status_code, answer.content) == (204, b""), answer.text

    async def ids() -> list[str]:
        answer = await cloud.http.get(path, headers=bearer(family.owner))
        return [each["id"] for each in conforms(answer, "drop_in_list")["drop_ins"]]

    def counted() -> list[int]:
        return [
            each.drop_ins  # type: ignore[attr-defined]
            for each in caplog.records
            if each.getMessage() == "a home's Drop In records were deleted"
        ]

    # None yet.
    await deletes()
    # Another home's, which has ended, by the same person.
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        store = PostgresStore(engine)
        elsewhere = await added(store, member_id=uuid.UUID(family.ids["member"]))
        async with store.transaction() as transaction:
            assert await transaction.end(elsewhere.id, "user", datetime.now(UTC))
    finally:
        await engine.dispose()
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        for tokens in (family.member, family.owner):
            drop_in = (await live(cloud, rooms, link, family, device, tokens))["id"]
            assert (await end(cloud, tokens, family, drop_in)).status_code == 200
            await ended(link, drop_in, "user")
        problem(await deleted(family.member), 403, "role_required")
        problem(await deleted(family.second), 403, "role_required")
        problem(await deleted(family.outsider), 404)
        problem(await deleted(family.owner, f"/app/v1/homes/{uuid.uuid7()}"), 404)
        problem(await deleted(None), 401)
        assert len(await ids()) == 2
        # One that waits for its device.
        starting = start(cloud, family.member, family, device.id)
        heard = await opened(link)
        await deletes()
        assert await ids() == []
        under_way = joins(rooms, heard, device)
        assert (await starting).status_code == 201
        # One under way goes on, and its device hears nothing.
        written = await ends_written(cloud)
        await deletes()
        assert await ids() == [under_way]
        assert await ends_written(cloud) == written
        await link.say({"type": "ping", "received": 0})
        assert (await link.hear())["type"] == "pong"
        # Its record, once it has ended, while the service allows no Drop In.
        await turned(cloud, False)
        await ended(link, under_way, "not_allowed")
        await deletes()
    assert await ids() == []
    # What their devices' sessions read stays, as for a Drop In that its device never took,
    # until the sweep forgets it; and the other home's record.
    assert (await records(cloud), await kept(cloud)) == (1, 4)
    assert await reason(cloud, under_way) == "not_allowed"
    assert counted() == [0, 2, 0, 1]


async def test_the_records_that_another_holds_are_waited_for_then_deleted(make_cloud) -> None:
    """A record that another request holds, such as an :end's, is deleted once it is let go,
    so that the list that the owner reads next holds none of those that had ended."""
    rooms = Rooms()
    cloud, family, device = await ready(make_cloud, rooms=rooms)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        drop_in = (await live(cloud, rooms, link, family, device))["id"]
        assert (await end(cloud, family.member, family, drop_in)).status_code == 200
        await ended(link, drop_in, "user")
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(
                text("SELECT id FROM drop_ins.drop_ins WHERE id = :id FOR UPDATE"),
                {"id": uuid.UUID(drop_in)},
            )
            deleting = asyncio.create_task(
                cloud.http.post(f"{family.path}/drop-ins:deleteEnded", headers=bearer(family.owner))
            )

            async def stalled() -> bool:
                return await waiting(cloud)

            await until(stalled)
            assert not deleting.done()
            await holder.commit()
        answer = await deleting
    finally:
        await engine.dispose()
    assert answer.status_code == 204, answer.text
    assert (await records(cloud), await kept(cloud)) == (0, 1)


# The examples.

# What the cloud makes up anew, for what the examples made up: the same for each of theirs;
# what it times; and what is for logs only, or a token, whose shape the rooms kept in memory
# give.
MADE = ("session", "etag")
TIMED = ("time", "create_time", "start_time", "end_time")
UNREAD = ("detail", "token")


class Replay:
    """An example of the app API's, step by step, against ``cloud``: ``known`` maps what the
    example made up to what the cloud made, and learns what the cloud makes up anew."""

    def __init__(self, cloud: Cloud, known: dict[str, str]) -> None:
        self.cloud = cloud
        self.known = known

    def ours(self, text: str) -> str:
        for theirs, mine in self.known.items():
            text = text.replace(theirs, mine)
        return text

    def matches(self, expected: Any, answered: Any) -> None:
        if isinstance(expected, dict):
            assert isinstance(answered, dict) and set(answered) == set(expected), answered
            for key, value in expected.items():
                if key in MADE:
                    assert self.known.setdefault(value, answered[key]) == answered[key], key
                elif key in TIMED or key in UNREAD:
                    assert isinstance(answered[key], str), key
                else:
                    self.matches(value, answered[key])
        elif isinstance(expected, list):
            assert len(answered) == len(expected), answered
            for each, other in zip(expected, answered, strict=True):
                self.matches(each, other)
        else:
            assert (self.ours(expected) if isinstance(expected, str) else expected) == answered

    def send(self, step: dict[str, Any], tokens: dict[str, Any]) -> asyncio.Task[httpx2.Response]:
        """The request of ``step``, under way, by the person of ``tokens``."""
        method, target = step["request"].split(" ", 1)
        body = step.get("message")
        request = self.cloud.http.request(
            method,
            self.ours(target),
            json=None if body is None else json.loads(self.ours(json.dumps(body))),
            headers=bearer(tokens) | step.get("headers", {}),
        )
        return asyncio.create_task(request)

    def answers(self, step: dict[str, Any], response: httpx2.Response) -> None:
        assert response.status_code == step["status"], response.text
        if "message" in step:
            self.matches(step["message"], response.json())
        else:
            assert response.content == b""


async def test_the_drop_in_examples_run_as_they_say(make_cloud) -> None:
    """The app's example of a Drop In and the cloud link's, whole: Linh turns her robot's
    Drop In on, drops in, hangs up, reads the home's records, drops in again, which the robot
    refuses, and deletes the record (the app API 1.17 and the cloud link 3.15,
    examples/drop-in.json)."""
    app = steps("app", "drop-in.json")
    said = [step["message"] for step in steps("cloud", "drop-in.json") if "message" in step]
    rooms = Rooms()
    cloud = await make_cloud(**QUICK, rooms=rooms)
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    _, _, example_home, _, example_device = app[0]["request"].split(" ")[1].split("/")[2:]
    # The robot's identifier is its own, as the example's.
    device = Device(uuid.UUID(example_device))
    await cloud.add_device(linh, home, device, name="Bi")
    await turned(cloud, True)
    replay = Replay(
        cloud, {example_home: home["id"], app[5]["message"]["member_id"]: home["member_id"]}
    )

    async def opens(index: int) -> dict[str, Any]:
        """The conversation.start that the device hears, whose room the cloud named anew."""
        heard = await opened(link)
        replay.known[said[index]["conversation"]] = heard["conversation"]
        replay.matches(said[index], heard)
        return heard

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        replay.matches(said[1], await link.open(**said[0]))
        replay.answers(app[1], await replay.send(app[0], linh))
        # Its Drop In turned on, through its control channel.
        turning = replay.send(app[2], linh)
        replay.matches(said[2], await link.hear())
        await link.say(said[3])
        replay.answers(app[3], await turning)
        # Linh drops in: the robot joins the room, and the cloud answers.
        starting = replay.send(app[4], linh)
        heard = await opens(4)
        joins(rooms, heard, device)
        replay.answers(app[5], await starting)
        room = heard["conversation"]
        assert rooms.tokens == [
            (room, f"device-{device.id}"),
            (room, f"person-{home['member_id']}"),
        ]
        # She hangs up.
        replay.answers(app[7], await replay.send(app[6], linh))
        replay.matches(said[5], await link.hear())
        replay.answers(app[9], await replay.send(app[8], linh))
        # She drops in again, and the robot refuses.
        refused = replay.send(app[10], linh)
        await opens(6)
        await link.say(said[7])
        replay.answers(app[11], await refused)
        # The record deleted.
        replay.answers(app[13], await replay.send(app[12], linh))
        # The robot hears nothing more.
        await link.say({"type": "ping", "received": 0})
        assert (await link.hear())["type"] == "pong"
    assert await records(cloud) == 0


async def test_the_example_of_deleting_the_ended_records_runs_as_it_says(make_cloud) -> None:
    """The app's example, whole: Linh deletes at once the records of the Drop Ins that have
    ended, while Minh's goes on with its record, asks again when the answer is lost, and Minh
    cannot delete them (the app API 1.20, examples/drop-in-records.json)."""
    app = steps("app", "drop-in-records.json")
    listed = app[1]["message"]["drop_ins"]
    minhs, linhs = listed
    rooms = Rooms()
    cloud = await make_cloud(**QUICK, rooms=rooms)
    family = await cloud.family()
    # The robot's identifier is its own, as the example's.
    device = Device(uuid.UUID(minhs["device_id"]))
    await cloud.add_device(family.owner, family.home, device, name="Bi")
    await turned(cloud, True)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**TAKES)
        # Linh dropped in this morning, and hung up; Minh drops in, and talks on.
        linh = (await live(cloud, rooms, link, family, device, family.owner))["id"]
        assert (await end(cloud, family.owner, family, linh)).status_code == 200
        await ended(link, linh, "user")
        minh = (await live(cloud, rooms, link, family, device, family.member))["id"]
        example_home = app[0]["request"].split(" ")[1].split("/")[4]
        replay = Replay(
            cloud,
            {
                example_home: family.home["id"],
                linhs["member_id"]: family.ids["owner"],
                minhs["member_id"]: family.ids["member"],
                linhs["id"]: linh,
                minhs["id"]: minh,
            },
        )
        for asked in (0, 2, 4, 6):
            replay.answers(app[asked + 1], await replay.send(app[asked], family.owner))
        replay.answers(app[9], await replay.send(app[8], family.member))
        # Minh's Drop In goes on.
        await link.say({"type": "ping", "received": 0})
        assert (await link.hear())["type"] == "pong"
    assert (await records(cloud), await kept(cloud)) == (1, 2)

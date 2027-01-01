# SPDX-License-Identifier: MIT
"""What the devices offer: what the cloud takes of a catalogue, and what the registry keeps of it
(docs/decisions/0035-the-assistant-acts-on-its-device.md). How a session reads one is in
test_sessions.py."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from app_api import Cloud, bearer
from device import Device
from link import linked, served, token
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.devices.adapters.postgres import PostgresStore
from ai_cloud.devices.api import Capabilities
from ai_cloud.devices.domain.capabilities import Catalogue, read_catalogue
from ai_cloud.shared.database import create_engine

pytestmark = pytest.mark.anyio


def defined(name: Any = "screen.set_mood", **changes: Any) -> dict[str, Any]:
    """A capability's definition, as a robot gives it."""
    return {
        "name": name,
        "description": "Đặt tâm trạng",
        # Out of the alphabet's order, which a model reads them in.
        "inputSchema": {"type": "object", "properties": {"mood": {"type": "string"}, "for": {}}},
        "_meta": {"ai-platform/safety": "informational", "ai-platform/version": 1},
        **changes,
    }


def answer(*definitions: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 2, "result": {"tools": list(definitions), "ttlMs": 60000}}


def test_a_catalogue_is_taken_as_the_device_gave_it() -> None:
    definitions = (defined("b", title="B", more=[1]), defined("a.b_c-D9"), defined("x" * 128))
    assert read_catalogue(answer(*definitions), 64, 8192) == Catalogue(definitions, 0)
    assert read_catalogue(answer(), 64, 8192) == Catalogue((), 0)


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("screen.set_mood", id="no object"),
        pytest.param(defined(None), id="a name that is no text"),
        pytest.param(defined(""), id="an empty name"),
        pytest.param(defined("x" * 129), id="a long name"),
        pytest.param(defined("set mood"), id="a name with a space"),
        pytest.param(defined("set_mood\n"), id="a name that ends its line"),
        pytest.param(defined("đặt"), id="a name past ASCII"),
        pytest.param(defined(description=None), id="no description"),
        pytest.param(defined(inputSchema=True), id="a schema that is no object"),
        pytest.param(defined(inputSchema={"type": "string"}), id="arguments that are no object"),
        pytest.param(defined(_meta=None), id="no metadata"),
        pytest.param(defined(_meta={"ai-platform/safety": 1}), id="no safety class"),
        pytest.param(defined("good"), id="a name that came already"),
    ],
)
def test_what_a_model_or_a_call_could_not_use_is_left_out(definition: Any) -> None:
    good, last = defined("good"), defined("last")
    taken = read_catalogue(answer(good, definition, last), 64, 8192)
    assert taken == Catalogue((good, last), 1)


def test_a_catalogue_is_taken_within_its_bounds() -> None:
    first, second, third = defined("first"), defined("second"), defined("third")
    assert read_catalogue(answer(first, second, third), 2, 8192) == Catalogue((first, second), 1)
    # Counted in characters, as the log and the configuration say, whatever their bytes.
    size = len(json.dumps(second, ensure_ascii=False, separators=(",", ":")))
    assert read_catalogue(answer(second), 64, size) == Catalogue((second,), 0)
    assert read_catalogue(answer(second, first), 64, size - 1) == Catalogue((first,), 1)


def test_of_two_with_one_name_the_first_is_taken() -> None:
    first = defined("first")
    again = first | {"description": "Another."}
    assert read_catalogue(answer(first, again), 64, 8192) == Catalogue((first,), 1)


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "id": 2, "error": {"code": -32601, "message": "no such method"}},
        {"jsonrpc": "2.0", "id": 2, "result": "tools"},
        {"jsonrpc": "2.0", "id": 2, "result": {"tools": {"name": "x"}}},
    ],
)
def test_an_answer_without_a_catalogue_is_none(payload: dict[str, Any]) -> None:
    assert read_catalogue(payload, 64, 8192) is None


# The registry.

KEEPING = "ai-cloud tests keeping"


@pytest.fixture
async def engine(cloud: Cloud) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(cloud.database, cloud.settings.database, KEEPING)
    try:
        yield engine
    finally:
        await engine.dispose()


async def update_times(cloud: Cloud) -> list[Any]:
    return [row.update_time for row in await cloud.sql("SELECT * FROM devices.capabilities")]


async def test_what_a_device_says_over_its_link_is_what_it_offers(make_cloud) -> None:
    """From the device's answer on its control channel to what the agent's process reads, until
    its home removes it."""
    cloud = await make_cloud(devices={"link": {"capabilities": 64}})
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    engine = create_engine(cloud.database, cloud.settings.database, KEEPING)
    offers = Capabilities(engine)
    try:
        assert await offers.offered(device.id) == ()
        async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
            await link.open()
            assert (await link.hear())["payload"]["method"] == "subscriptions/listen"
            asked = await link.hear()
            assert asked["payload"]["method"] == "tools/list"
            said = {"type": "mcp", "seq": 1, "reply_to": asked["seq"], "payload": answer(defined())}
            await link.say(said)
            async with asyncio.timeout(5):
                while not (offered := await offers.offered(device.id)):
                    await asyncio.sleep(0.02)
        [capability] = offered
        assert (capability.name, capability.safety) == ("screen.set_mood", "informational")
        # Unchanged, the order of its keys included (EXT-10).
        assert json.dumps(capability.definition) == json.dumps(defined())
        removed = await cloud.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        assert await offers.offered(device.id) == ()
        assert await update_times(cloud) == []
    finally:
        await engine.dispose()


async def test_a_catalogue_replaces_the_one_before_if_it_differs(cloud, engine) -> None:
    tokens = await cloud.sign_in()
    device = Device()
    await cloud.add_device(tokens, await cloud.create_home(tokens), device)
    store, offers = PostgresStore(engine), Capabilities(engine)

    async def keep(*definitions: dict[str, Any], since: timedelta = timedelta(0)) -> None:
        async with store.transaction() as kept:
            registered = (await kept.registrations([device.id]))[device.id]
            await kept.keep_capabilities(device.id, registered + since, definitions)

    await keep(defined("one"), defined("two"))
    [first] = await update_times(cloud)
    await keep(defined("one"), defined("two"))
    assert await update_times(cloud) == [first]  # the same writes nothing
    await keep(defined("three"))
    assert [each.name for each in await offers.offered(device.id)] == ["three"]
    [second] = await update_times(cloud)
    assert second > first
    # A session of a registration that its home no longer has says nothing of the next one.
    await keep(defined("four"), since=timedelta(seconds=-1))
    assert [each.name for each in await offers.offered(device.id)] == ["three"]
    await keep()
    assert await offers.offered(device.id) == ()
    assert await offers.offered(uuid.uuid7()) == ()


async def test_a_catalogue_kept_as_its_device_goes_waits_for_it_and_keeps_nothing(
    cloud, engine
) -> None:
    tokens = await cloud.sign_in()
    device = Device()
    await cloud.add_device(tokens, await cloud.create_home(tokens), device)
    store = PostgresStore(engine)
    async with store.transaction() as read:
        registered = (await read.registrations([device.id]))[device.id]

    async def keep() -> None:
        async with store.transaction() as kept:
            await kept.keep_capabilities(device.id, registered, [defined()])

    elsewhere = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests removing")
    try:
        async with elsewhere.begin() as removing:
            gone = text("DELETE FROM devices.devices WHERE id = :device")
            await removing.execute(gone, {"device": device.id})
            keeping = asyncio.create_task(keep())
            async with asyncio.timeout(5):
                while not await waits(elsewhere):
                    await asyncio.sleep(0.02)
        await asyncio.wait_for(keeping, 5)
    finally:
        await elsewhere.dispose()
    assert await update_times(cloud) == []


async def waits(engine: AsyncEngine) -> bool:
    """Whether a connection that keeps a catalogue waits for a lock."""
    async with engine.connect() as connection:
        found = await connection.exec_driver_sql(
            "SELECT count(*) FROM pg_stat_activity "
            f"WHERE application_name = '{KEEPING}' AND wait_event_type = 'Lock'"
        )
        return found.scalar_one() > 0

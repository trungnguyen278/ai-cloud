# SPDX-License-Identifier: MIT
"""The devices' control channel (platform/protocols/cloud/README.md: The control channel,
Staying connected, The session, Errors), on a WebSocket that uvicorn serves, against
PostgreSQL and Redis."""

import asyncio
import base64
import contextlib
import json
import logging
import socket
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from random import Random
from string import ascii_letters
from typing import Any

import httptools
import httpx2
import pytest
import redis.asyncio
from app_api import Cloud, bearer, conforms, problem
from device import Device
from examples import steps
from link import (
    DEEP,
    PATH,
    WAIT,
    Link,
    hello,
    linked,
    port,
    refused,
    running,
    served,
    token,
    url,
)
from outage import Outage
from releases import publishing
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.devices.adapters.postgres import PostgresStore, PostgresTransaction
from ai_cloud.devices.adapters.redis import (
    ANSWERS_PREFIX,
    PRESENCE_PREFIX,
    REQUESTS,
    SESSION_PREFIX,
    RedisPresence,
    RedisRelay,
    _relayed,
)
from ai_cloud.devices.api import (
    CONNECTION_RATE_PREFIX,
    DEVICE_RELAY_RATE_PREFIX,
    LINK_VERSION,
    MAX_MESSAGE,
    RELAY_RATE_PREFIX,
    consumers,
)
from ai_cloud.devices.domain.link import DROP_IN_MINOR, SETUP_MINOR, carried
from ai_cloud.devices.domain.requests import (
    CONFIGURE,
    Answered,
    DeviceRequest,
    Relayed,
    Replied,
    Reply,
)
from ai_cloud.devices.service.links import Links, Session
from ai_cloud.drop_ins.api import DropIns
from ai_cloud.entry import websocket
from ai_cloud.entry.api import ApiServer, server_config
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Event
from ai_cloud.shared.rates import RatesUnavailable, RedisRateLimiter
from ai_cloud.updates.api import Updates

pytestmark = pytest.mark.anyio

# Short times, so that what waits for them is quick.
QUICK = {"devices": {"link": {"check_interval": 0.2, "presence_ttl": 2, "close_timeout": 1}}}
# The cloud answers each ping at once, for the window of a device that reads nothing to fill
# soon.
MANY = {"rate": 100_000, "burst": 100_000, "backlog": 100_000}


async def registered(cloud: Cloud) -> tuple[dict[str, Any], dict[str, Any], Device]:
    """An owner, her home, and a device registered into it."""
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    return tokens, home, device


async def shown(cloud: Cloud, tokens: dict[str, Any], home: dict[str, Any], device: Device) -> Any:
    response = await cloud.http.get(
        f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
    )
    assert response.status_code == 200, response.text
    return conforms(response, "device")


async def until(condition: Any) -> None:
    """Wait for ``condition``, a coroutine function, to hold."""
    async with asyncio.timeout(5):
        while not await condition():
            await asyncio.sleep(0.02)


# The handshake.


async def test_a_device_without_a_valid_token_is_refused(cloud) -> None:
    tokens, _, device = await registered(cloud)
    async with served(cloud) as url:
        for access_token in (None, "", "not-a-token", tokens["access_token"]):
            refusal = await refused(url, access_token)
            assert refusal.status == 401
            assert refusal.headers["content-type"] == "application/problem+json"
            assert refusal.headers["www-authenticate"] == 'Bearer error="invalid_token"'
            assert refusal.body["status"] == 401
        # With a token of its own, it connects.
        async with linked(url, await token(cloud, device)) as link:
            await link.open()


def signed(cloud: Cloud, device: Device, **changes: Any) -> str:
    """An access token that the cloud's key signs for ``device``, as the token endpoint's,
    with ``changes``."""
    issued = int(time.time())
    claims = {
        "iss": cloud.settings.tokens.issuer,
        "sub": str(device.id),
        "aud": "device",
        "client_id": str(device.id),
        "iat": issued,
        "exp": issued + 600,
        "jti": str(uuid.uuid7()),
        **changes,
    }
    return cloud.keys.sign(
        {key: value for key, value in claims.items() if value is not None}, typ="at+jwt"
    )


async def test_a_token_must_be_a_device_s_own(cloud) -> None:
    _, _, device = await registered(cloud)
    other = str(uuid.uuid7())
    async with served(cloud) as url:
        for changes in (
            {"exp": int(time.time()) - 100},  # expired, past the leeway
            {"aud": "app"},
            {"iss": "someone"},
            {"client_id": other},  # another device's
            {"sub": "not a device"},
            {"client_id": None},
            {"iat": "1700000000"},
        ):
            refusal = await refused(url, signed(cloud, device, **changes))
            assert refusal.status == 401, changes
        async with linked(url, signed(cloud, device)) as link:
            await link.open()


async def test_a_removed_device_is_refused_and_its_old_tokens_with_it(cloud) -> None:
    tokens, home, device = await registered(cloud)
    before = signed(cloud, device, iat=int(time.time()) - 60)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as url:
        assert (await cloud.http.delete(path, headers=bearer(tokens))).status_code == 204
        assert (await refused(url, before)).status == 401
        # Set up again, it is a new registration: a token from before it opens nothing.
        await cloud.add_device(tokens, home, device)
        refusal = await refused(url, before)
        assert refusal.status == 401
        assert "older than" in refusal.body["detail"]
        async with linked(url, await token(cloud, device)) as link:
            await link.open()


# The loggers of the test's own clients, which log at DEBUG what the cloud's may not.
TEST_CLIENTS = ("websockets.client", "httpx2", "httpcore2")


async def test_no_record_holds_a_token_or_what_a_device_says(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """At DEBUG, as an operator would log to see why devices drop, no record holds a device's
    access token, which websockets logs with each header of a handshake, nor what the device
    says, which it logs with each frame, nor the app's token (SEC-5). The test's own device, a
    websockets client, logs them, and its records are left out, with its HTTP client's."""
    assert logging.getLogger("uvicorn.error").isEnabledFor(logging.DEBUG)
    tokens, home, device = await registered(cloud)
    access = await token(cloud, device)
    async with running(cloud) as server:
        async with linked(url(server), access) as link:
            await link.open()
            await link.say({"type": "bye", "reason": "stopping"})
            assert await link.ended() == 1000
        shown_at = f"http://127.0.0.1:{port(server)}/app/v1/homes/{home['id']}/devices/{device.id}"
        async with httpx2.AsyncClient(trust_env=False) as app:
            assert (await app.get(shown_at, headers=bearer(tokens))).status_code == 200
    # The start of the device's hello, as a frame's line shows it.
    said = json.dumps(hello())[:24]
    tests, clouds = [], []
    for each in caplog.records:
        (tests if each.name.startswith(TEST_CLIENTS) else clouds).append(each.getMessage())
    # The test's device logs its token and its hello as websockets would in the cloud.
    for held in (access, said):
        assert [line for line in tests if held in line]
    for held in (access, tokens["access_token"], said):
        assert not [line for line in clouds if held in line]


# The hellos.


async def test_the_hellos_open_a_session(cloud) -> None:
    tokens, home, device = await registered(cloud)
    assert "kind" not in await shown(cloud, tokens, home, device)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            major, minor = LINK_VERSION
            answer = await link.open(protocol=f"{major}.{minor + 1}")
            assert answer["protocol"] == f"{major}.{minor}"  # the lower of the two minors
            assert answer["resumed"] is False
            assert uuid.UUID(answer["session"]).version == 7
            assert answer["ping_interval"] == cloud.settings.devices.link.ping_interval
            # The cloud holds conversations with a device that holds them, in every minor
            # version.
            assert answer["conversations"] is True
            assert answer["events"] == []
            assert abs(datetime.fromisoformat(answer["time"]) - datetime.now(UTC)).seconds < 5
            seen = await shown(cloud, tokens, home, device)
            assert seen["connected"] is True
            assert (seen["kind"], seen["model"], seen["software"]) == (
                "robot",
                "concept-v0",
                "0.4.0",
            )
            await link.say({"type": "bye", "reason": "stopping"})
            assert await link.ended() == 1000
        await until(lambda: _disconnected(cloud, tokens, home, device))
        # What its latest hello said stays.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(device={"kind": "robot", "model": "concept-v1", "software": "0.5.0"})
            seen = await shown(cloud, tokens, home, device)
            assert (seen["model"], seen["software"]) == ("concept-v1", "0.5.0")


async def _disconnected(cloud: Cloud, tokens: Any, home: Any, device: Device) -> bool:
    return (await shown(cloud, tokens, home, device))["connected"] is False


@pytest.mark.parametrize(
    ("first", "reason"),
    [
        pytest.param(
            json.dumps(hello(protocol="4.0", device="a new shape")),
            "unsupported_protocol",
            id="another major",
        ),
        pytest.param(json.dumps(hello(protocol="03.1")), None, id="the major written 03"),
        pytest.param(json.dumps(hello(protocol="3.0")), None, id="an older minor"),
        pytest.param(
            json.dumps(hello(protocol="2.9")), "unsupported_protocol", id="an older major"
        ),
        pytest.param(json.dumps({"type": "ping", "received": 0}), "no_hello", id="a ping"),
        pytest.param(json.dumps(hello(languages=[])), "invalid_message", id="invalid"),
        pytest.param(
            json.dumps(hello(device={"kind": "robot", "model": "m", "software": "\ud800"})),
            "invalid_message",
            id="a lone surrogate where the schema takes any text",
        ),
        # PostgreSQL's text holds no U+0000: the hello fails before the cloud keeps it.
        pytest.param(
            json.dumps(hello(device={"kind": "robot", "model": "m", "software": "0.4" + chr(0)})),
            "invalid_message",
            id="U+0000 where the schema takes any text",
        ),
        pytest.param(
            json.dumps(
                hello(events=[{"name": "x", "description": "x", "schema": {"maximum": 0}}])
            ).replace('"maximum": 0', '"maximum": NaN'),
            "invalid_message",
            id="NaN where the schema takes anything",
        ),
        pytest.param(json.dumps(hello(protocol="3")), "invalid_message", id="no minor"),
        pytest.param(json.dumps({"type": "ping"}), "invalid_message", id="a ping that fails"),
        pytest.param("[1, 2]", "invalid_message", id="no object"),
        pytest.param("not JSON", "invalid_message", id="no JSON"),
        pytest.param('{"type": "hello", "x": NaN}', "invalid_message", id="NaN"),
        pytest.param('{"type": "hello", "x": "\\ud800"}', "invalid_message", id="a lone surrogate"),
        pytest.param(b"\x00binary", "invalid_message", id="binary"),
        pytest.param(json.dumps(hello()).encode(), "invalid_message", id="a hello in binary"),
        pytest.param(DEEP, "invalid_message", id="nested too deep"),
        pytest.param(
            json.dumps(hello())[:-1] + ', "x": 1e400}',
            "invalid_message",
            id="a number past a double",
        ),
        # The schema's uniqueItems compares what it holds; JSON Schema's own way takes a time
        # that grows as the square of their number, and recurses as deep as they nest.
        pytest.param(
            json.dumps(hello(languages=[{"n": n} for n in range(6000)])),
            "invalid_message",
            id="many items to compare",
        ),
        pytest.param(
            json.dumps(hello(languages=[json.loads("[" * 400 + "]" * 400)] * 2)),
            "invalid_message",
            id="nested items to compare",
        ),
    ],
)
async def test_a_first_message_that_is_no_hello_ends_the_session(
    cloud, first: Any, reason: str | None
) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.say(first)
        answer = await link.hear()
        if reason is None:
            assert answer["type"] == "hello"  # 03 is the major 3
            return
        # What it could not answer, the bye says, for the device's logs (Messages, Validation).
        if reason == "invalid_message":
            assert answer.pop("message")
        if reason == "no_hello":
            assert answer.pop("message") == "the first message was not a hello"
        assert answer == {"type": "bye", "reason": reason}
        assert await link.ended() == 1000


async def test_a_device_that_says_no_hello_in_time_is_told(make_cloud) -> None:
    # A takeover's wait is shorter than the hello's, as the configuration keeps it.
    cloud = await make_cloud(devices={"link": {"hello_timeout": 0.2, "takeover_timeout": 0.1}})
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        assert await link.hear() == {
            "type": "bye",
            "reason": "no_hello",
            "message": "the hello did not come in time",
        }
        assert await link.ended() == 1000


async def test_a_device_may_end_before_its_hello(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.say({"type": "bye", "reason": "stopping"})
        # Nothing comes back but the close.
        with pytest.raises(ConnectionClosed) as closed:
            async with asyncio.timeout(5):
                await link.ws.recv()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1000
    assert (await shown(cloud, tokens, home, device))["connected"] is False


async def test_a_conversation_the_cloud_does_not_hold_ends(cloud) -> None:
    _, _, device = await registered(cloud)
    conversation = str(uuid.uuid7())
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(conversation=conversation)
        assert await link.hear() == {
            "type": "conversation.end",
            "seq": 1,
            "conversation": conversation,
            "reason": "lost",
        }


# The session.


async def test_pings_say_what_was_received(cloud) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say({"type": "ping", "received": 0})
        assert await link.hear() == {"type": "pong", "received": 0}
        await link.say({"type": "device.changed", "seq": 1, "languages": ["en"]})
        await link.say({"type": "device.changed", "seq": 2})
        # Answered once handled, after the first: a pong counts only what was handled.
        assert (await link.hear())["reply_to"] == 2
        # Sent again on a new connection, and taken already: ignored (SES-6).
        await link.say({"type": "device.changed", "seq": 2, "languages": ["vi"]})
        await link.say({"type": "device.changed", "seq": 1, "languages": ["vi"]})
        await link.say({"type": "ping", "received": 0})
        assert await link.hear() == {"type": "pong", "received": 2}
        # A message that skips a number ends the session.
        await link.say(
            {"type": "event", "seq": 4, "name": "x", "time": "2026-11-11T00:00:00Z", "data": {}}
        )
        assert await link.hear() == {"type": "bye", "reason": "out_of_sequence"}
        assert await link.ended() == 1000


async def test_a_message_the_cloud_cannot_take_gets_an_error(cloud) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say({"type": "device.changed", "seq": 1})
        error = await link.hear()
        assert (error["type"], error["seq"], error["reply_to"]) == ("error", 1, 1)
        assert error["code"] == "invalid_message"
        await link.say(
            {
                "type": "conversation.request",
                "seq": 2,
                "conversation": str(uuid.uuid7()),
                "trigger": "wake_word",
                "context": {"battery": None, "charging": None},
            }
        )
        error = await link.hear()
        assert (error["seq"], error["reply_to"], error["code"]) == (2, 2, "unavailable")
        # What the cloud does not take yet, or the cloud sends, or came already, it ignores.
        for ignored in (
            {"type": "mcp", "seq": 3, "payload": {"jsonrpc": "2.0", "method": "x"}},
            {"type": "something.new", "seq": 4},
            {"type": "error", "seq": 5, "reply_to": 1, "code": "busy", "message": "busy"},
            {"type": "pong", "received": 0},
            {"type": "reconnect"},
            hello(),
        ):
            await link.say(ignored)
        # Answered once those before it were handled.
        await link.say({"type": "device.changed", "seq": 6})
        assert (await link.hear())["reply_to"] == 6
        await link.say({"type": "ping", "received": 2})
        assert await link.hear() == {"type": "pong", "received": 6}


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param({"type": "ping"}, id="a ping that fails"),
        pytest.param("not JSON", id="no JSON"),
        # One message per text frame: a binary frame is no message, whatever it holds.
        pytest.param(
            json.dumps({"type": "device.changed", "seq": 1, "languages": ["en"]}).encode(),
            id="binary",
        ),
        pytest.param({"type": "event", "name": "x"}, id="no number"),
        pytest.param({"type": ["device.changed"], "seq": 1}, id="a type that is no text"),
        pytest.param('{"type": "device.changed", "seq": 1, "x": 1e400}', id="past a double"),
    ],
)
async def test_a_frame_the_cloud_cannot_answer_ends_the_session(cloud, frame: Any) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await link.say(frame)
        bye = await link.hear()
        assert (bye["type"], bye["reason"]) == ("bye", "invalid_message")
        assert bye["message"]
        assert await link.ended() == 1000


async def test_a_silent_connection_is_given_up(make_cloud) -> None:
    """After three intervals, and hello_timeout more for the first message after the hellos,
    without a Close frame (Staying connected, since 3.10 and 3.11)."""
    cloud = await make_cloud(
        devices={"link": {"ping_interval": 0.2, "hello_timeout": 0.4, "takeover_timeout": 0.2}}
    )
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        said = time.monotonic()
        await link.open()
        assert await link.ended() is None
        # Three intervals and hello_timeout, from when the cloud read the device's hello:
        # neither three intervals alone nor four, and no Close frame waited for.
        assert 1 - 0.05 <= time.monotonic() - said < 1 + 0.2
    await until(lambda: _disconnected(cloud, tokens, home, device))


async def test_too_many_messages_are_dropped_and_said_so(make_cloud) -> None:
    # They come at once, within a burst: the first is handled, the next waits its turn, and
    # the backlog is full for the others.
    cloud = await make_cloud(devices={"link": {"rate": 2, "burst": 10, "backlog": 1}})
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        for seq in range(1, 11):
            await link.say({"type": "device.changed", "seq": seq, "languages": ["en"]})
        error = await link.hear()
        assert (error["type"], error["code"], error["seq"]) == ("error", "rate_limited", 1)
        assert 2 <= error["reply_to"] <= 10
        # Said once, until what waits has been handled.
        await link.say({"type": "ping", "received": 1})
        assert await link.hear() == {"type": "pong", "received": 10}


async def test_a_message_larger_than_the_protocol_allows_closes_the_connection(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Whichever side received it, the session ends (Messages, Sizes)."""
    _, _, device = await registered(cloud)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            text = json.dumps({"type": "event", "seq": 1, "pad": "x" * (1 << 20)})
            await link.say(text)
            assert await link.ended() == 1009
        await until(lambda: _ended_as(caplog, ["too_big"]))
        # The device's own 1009, over a message from the cloud.
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            await link.ws.close(1009)
        await until(lambda: _ended_as(caplog, ["too_big", "too_big"]))


# The smallest fragment that a side sends, but its message's last (Frames, since 3.4).
KIB = 1024


@pytest.mark.parametrize("compression", ["deflate", None])
async def test_a_message_of_1_mib_is_read_and_one_byte_more_is_not(
    cloud, compression: str | None
) -> None:
    """A side receives every message up to 1 MiB, one of exactly 1 MiB included (Messages,
    Sizes, since 3.3): uvicorn's limit counts as the protocol does, in one frame or in
    fragments of 1 KiB, the smallest that a side sends (Frames, since 3.4), back to back.
    The cloud declines compression, with which websockets refuses some messages of 1 MiB."""
    _, _, device = await registered(cloud)
    random = Random(3)
    access_token = await token(cloud, device)
    async with served(cloud) as url, linked(url, access_token, compression=compression) as link:
        assert link.ws.protocol.extensions == []
        await link.open()
        for pad in ("x" * MAX_MESSAGE, "".join(random.choices(ascii_letters, k=MAX_MESSAGE))):
            text = _ping(MAX_MESSAGE, pad)
            await link.say(text)
            assert await link.hear() == {"type": "pong", "received": 0}
            # websockets sends what it is given in pieces as one message, in fragments.
            fragments = [text[n : n + KIB] for n in range(0, len(text), KIB)]
            await link.ws.send(fragments)
            await link.ws.send(fragments)
            assert await link.hear() == {"type": "pong", "received": 0}
            assert await link.hear() == {"type": "pong", "received": 0}
        await link.say(_ping(MAX_MESSAGE + 1, pad))
        assert await link.ended() == 1009


def _ping(size: int, pad: str) -> str:
    """A ping of ``size`` bytes of UTF-8, with a field of ``pad``'s ASCII that the schema
    allows."""
    bare = json.dumps({"type": "ping", "received": 0, "pad": ""})
    text = bare[:-2] + pad[: size - len(bare)] + bare[-2:]
    assert len(text.encode()) == size
    return text


async def _ended_as(caplog: pytest.LogCaptureFixture, ended: list[str]) -> bool:
    return [
        each.ended  # type: ignore[attr-defined]
        for each in caplog.records
        if each.getMessage() == "a device's control channel closed"
    ] == ended


# Replaced and revoked.


async def test_a_newer_connection_replaces_the_older(make_cloud) -> None:
    first = await make_cloud()
    second = await make_cloud(keys=first.keys)  # replicas share their keys
    tokens, home, device = await registered(first)
    async with (
        served(first) as here,
        served(second) as there,
        linked(here, await token(first, device)) as older,
    ):
        await older.open()
        async with linked(here, await token(first, device)) as newer:
            await newer.open()
            assert await older.hear() == {"type": "bye", "reason": "replaced"}
            assert await older.ended() == 1000
            # On another replica too.
            async with linked(there, await token(first, device)) as newest:
                await newest.open()
                assert await newer.hear() == {"type": "bye", "reason": "replaced"}
                assert (await shown(first, tokens, home, device))["connected"] is True
                await newest.say({"type": "ping", "received": 0})
                assert await newest.hear() == {"type": "pong", "received": 0}
    await until(lambda: _disconnected(first, tokens, home, device))


async def test_a_removed_device_is_told_wherever_it_is_connected(make_cloud) -> None:
    first = await make_cloud()
    second = await make_cloud(keys=first.keys)  # replicas share their keys
    tokens, home, device = await registered(first)
    async with served(first) as here, linked(here, await token(first, device)) as link:
        await link.open()
        removed = await second.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        assert await link.hear() == {"type": "bye", "reason": "revoked"}
        assert await link.ended() == 1000
    assert await first.redis("EXISTS", f"{PRESENCE_PREFIX}{device.id}") == 0


async def test_a_device_that_leaves_its_home_is_removed_then_told(cloud) -> None:
    """As removing it in the app does (leave, since 3.2)."""
    tokens, home, device = await registered(cloud)
    devices = f"/app/v1/homes/{home['id']}/devices"
    access_token = await token(cloud, device)
    async with served(cloud) as url:
        async with linked(url, access_token) as link:
            assert (await link.open())["protocol"] == "3.8"
            await link.say({"type": "leave", "seq": 1})
            assert await link.hear() == {"type": "bye", "reason": "left"}
            assert await link.ended() == 1000
        # The app no longer lists it, and its tokens and its assertions are refused.
        listed = await cloud.http.get(devices, headers=bearer(tokens))
        assert listed.json()["devices"] == []
        read = await cloud.http.get(f"{devices}/{device.id}", headers=bearer(tokens))
        assert read.status_code == 404
        assert (await refused(url, access_token)).status == 401
        asked = await cloud.device_token(device.assertion(cloud.token_endpoint))
        assert (asked.status_code, asked.json()["error"]) == (401, "invalid_client")
    assert await cloud.redis("EXISTS", f"{PRESENCE_PREFIX}{device.id}") == 0


async def test_a_deleted_home_s_devices_are_told(cloud) -> None:
    _, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await home_deleted(cloud, home)
        assert await link.hear() == {"type": "bye", "reason": "revoked"}


async def home_deleted(cloud: Cloud, home: dict[str, Any]) -> None:
    """Hand the devices' consumer the event of ``home``'s deletion, as the worker would."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    client = redis.asyncio.Redis.from_url(cloud.redis_url)
    try:
        [handler] = [
            each.handlers[HomeDeleted.TYPE]
            for each in consumers(cloud.settings.devices, engine, client)
            if HomeDeleted.TYPE in each.handlers
        ]
        data = {"home_id": home["id"]}
        await handler(
            Event(uuid.uuid7(), "/accounts", HomeDeleted.TYPE, "s", datetime.now(UTC), data)
        )
    finally:
        await client.aclose()
        await engine.dispose()


async def test_a_lost_hint_is_found_by_the_next_check(make_cloud) -> None:
    cloud = await make_cloud(**QUICK)
    _, _, device = await registered(cloud)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            # Another connection took over, and its hint was lost.
            await cloud.redis("SET", f"{PRESENCE_PREFIX}{device.id}", str(uuid.uuid7()))
            assert await link.hear() == {"type": "bye", "reason": "replaced"}
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            # The device was removed and registered again, and the hints lost.
            bumped = "UPDATE devices.devices SET create_time = create_time + interval '1 second'"
            await cloud.sql(f"{bumped} WHERE id = :id", id=device.id)
            assert await link.hear() == {"type": "bye", "reason": "revoked"}
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            # The device was removed, and the hint lost.
            await cloud.sql("DELETE FROM devices.devices WHERE id = :id", id=device.id)
            assert await link.hear() == {"type": "bye", "reason": "revoked"}


async def test_the_presence_of_a_connection_is_kept_while_it_is_open(make_cloud) -> None:
    cloud = await make_cloud(**QUICK)
    tokens, home, device = await registered(cloud)
    key = f"{PRESENCE_PREFIX}{device.id}"
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        held = await cloud.redis("GET", key)
        # Past its first time to live, kept by the checks.
        await asyncio.sleep(2.5)
        assert await cloud.redis("GET", key) == held
        assert 0 < await cloud.redis("PTTL", key) <= 2000
        # Lost, as Redis may lose it: the next check notes it again.
        await cloud.redis("DEL", key)
        await until(lambda: _connected(cloud, tokens, home, device))
        await link.say({"type": "ping", "received": 0})
        assert await link.hear() == {"type": "pong", "received": 0}


async def _connected(cloud: Cloud, tokens: Any, home: Any, device: Device) -> bool:
    return (await shown(cloud, tokens, home, device))["connected"] is True


async def test_presence_names_a_device_s_newest_connection(cloud) -> None:
    client = redis.asyncio.Redis.from_url(cloud.redis_url)
    presence = RedisPresence(client, 60)
    device, older, newer = uuid.uuid7(), uuid.uuid7(), uuid.uuid7()
    try:
        assert await presence.arrive(device, older) is None
        assert await presence.connected([device, uuid.uuid7()]) == {device}
        assert await presence.connection(device) == older
        assert await presence.arrive(device, newer) == older
        assert await presence.connection(device) == newer
        assert await presence.keep([(device, older), (device, newer)]) == {(device, older)}
        await presence.leave(device, older)  # replaced: it leaves nothing
        assert await presence.connected([device]) == {device}
        await presence.leave(device, newer)
        assert await presence.connected([device]) == set()
        assert await presence.connection(device) is None
        assert await presence.keep([]) == set()
        assert await presence.connected([]) == set()
    finally:
        await client.aclose()


# Going away.


async def test_a_replica_that_goes_away_asks_its_devices_to_connect_again(cloud) -> None:
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)
    async with served(cloud) as url, linked(url, access_token) as link:
        await link.open()
        server_going = asyncio.create_task(cloud.app.state.going_away())
        assert await link.hear() == {"type": "reconnect"}
        assert await link.ended() == 1012
        await server_going
        # It takes no new connection meanwhile.
        assert (await refused(url, access_token)).status == 503


async def test_a_server_that_stops_asks_its_devices_to_connect_again(cloud) -> None:
    _, _, device = await registered(cloud)
    serving = contextlib.AsyncExitStack()
    url = await serving.enter_async_context(served(cloud))
    try:
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            stopping = asyncio.create_task(serving.aclose())
            assert await link.hear() == {"type": "reconnect"}
            assert await link.ended() == 1012
            await stopping
    finally:
        await serving.aclose()


async def test_hints_are_heard_after_a_long_silence(make_cloud) -> None:
    # Redis's client gives up on an answer after its timeout: listening for hints waits on
    # without it.
    cloud = await make_cloud(redis={"timeout": 0.5}, events={"read_wait": 0.2})
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await asyncio.sleep(1)  # the silence itself, longer than the client's timeout
        removed = await cloud.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        assert await link.hear() == {"type": "bye", "reason": "revoked"}


async def test_a_replica_checks_its_devices_in_one_statement_however_many(cloud) -> None:
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with PostgresStore(engine).transaction() as store:
            # More than a statement takes parameters, which IN would spend one for each.
            assert await store.registrations([uuid.uuid7() for _ in range(40_000)]) == {}
    finally:
        await engine.dispose()


async def test_a_device_removed_before_its_hello_is_told(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        removed = await cloud.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        assert await link.hear() == {"type": "bye", "reason": "revoked"}
        assert await link.ended() == 1000


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM devices.devices WHERE id = :id",
        # Removed, and registered again.
        "UPDATE devices.devices SET create_time = create_time + interval '1 second' WHERE id = :id",
    ],
    ids=["removed", "registered again"],
)
async def test_a_device_removed_as_it_says_hello_is_told(cloud, change: str) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        # After its connection opened, with the hint lost.
        await cloud.sql(change, id=device.id)
        await link.say(hello())
        assert await link.hear() == {"type": "bye", "reason": "revoked"}
        assert await link.ended() == 1000


async def test_a_replica_that_goes_away_closes_a_connection_without_a_session(cloud) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await cloud.app.state.going_away()
        # It sends nothing before the device's hello: no reconnect, for no session.
        assert await link.ended() == 1012


async def test_what_is_not_a_hint_is_ignored(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open()
        await cloud.redis("PUBLISH", "devices:hints", "not a device")
        removed = await cloud.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        assert await link.hear() == {"type": "bye", "reason": "revoked"}


async def test_a_server_stops_even_if_its_devices_cannot_be_asked_to_connect_again(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    _, _, device = await registered(cloud)

    async def failing() -> None:
        raise RuntimeError("for the test")

    cloud.app.state.going_away = failing
    serving = contextlib.AsyncExitStack()
    url = await serving.enter_async_context(served(cloud))
    try:
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            await serving.aclose()
            # uvicorn closes the connection itself.
            assert await link.ended() == 1012
    finally:
        await serving.aclose()
    assert "could not be asked to connect again" in caplog.text


async def reading_nothing(cloud: Cloud, server: ApiServer, device: Device) -> ClientConnection:
    """A session of ``device``, at ``server``, that reads nothing and has little room for what
    it does not read, once what the cloud sends it waits: past what its connection buffers.
    The cloud must answer at once what it sends (MANY)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port(server)))
    reader = await connect(
        url(server),
        sock=sock,
        additional_headers={"Authorization": f"Bearer {await token(cloud, device)}"},
        ping_interval=None,
        max_queue=1,
    )
    [connection] = server.server_state.connections
    transport = connection.transport  # type: ignore[attr-defined]
    transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
    await reader.send(json.dumps(hello()))
    await until(lambda: cloud.redis("EXISTS", PRESENCE_PREFIX + str(device.id)))
    # Errors, until the cloud's writes wait.
    seq = 0
    async with asyncio.timeout(30):
        while transport.get_write_buffer_size() < 2**16:
            for _ in range(100):
                seq += 1
                await reader.send(json.dumps({"type": "device.changed", "seq": seq}))
            await asyncio.sleep(0)
    return reader


async def test_a_server_stops_in_time_though_a_device_reads_nothing(make_cloud) -> None:
    cloud = await make_cloud(
        api={"shutdown_timeout": 1}, devices={"link": {**MANY, "close_timeout": 1}}
    )
    tokens, home, device = await registered(cloud)
    config = server_config(cloud.app, cloud.settings, host="127.0.0.1", port=0, lifespan="off")
    server = ApiServer(config, cloud.app.state.going_away)
    serving = asyncio.create_task(server.serve())
    try:

        async def started() -> bool:
            return server.started

        await until(started)
        reader = await reading_nothing(cloud, server, device)
        server.should_exit = True
        # Its sessions' close_timeout, then its own shutdown_timeout.
        async with asyncio.timeout(4):
            await serving
        reader.transport.abort()
    finally:
        server.force_exit = server.should_exit = True
        serving.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await serving
    assert not await cloud.redis("EXISTS", PRESENCE_PREFIX + str(device.id))
    assert await _disconnected(cloud, tokens, home, device)  # and registered still


# What one device can exhaust (docs/decisions/0012-what-one-device-can-exhaust.md).


async def test_a_device_that_reads_nothing_is_cut_once_its_session_ends(make_cloud) -> None:
    cloud = await make_cloud(
        api={"ws_close_timeout": 0.5}, devices={"link": {**MANY, "close_timeout": 0.5}}
    )
    _, _, device = await registered(cloud)
    async with running(cloud) as server:
        reader = await reading_nothing(cloud, server, device)
        # A frame that the cloud cannot answer ends the session, whose bye cannot leave.
        await reader.send(b"binary")

        async def cut() -> bool:
            return not server.server_state.connections

        await until(cut)
        reader.transport.abort()


async def test_a_close_waits_for_the_device_s_own_no_longer_than_ws_close_timeout(
    make_cloud,
) -> None:
    cloud = await make_cloud(api={"ws_close_timeout": 0.5})
    _, _, device = await registered(cloud)
    async with running(cloud) as server, linked(url(server), await token(cloud, device)) as link:
        await link.open()
        # A device that hears nothing more, so never answers the cloud's close.
        link.ws.transport.pause_reading()
        await link.say(b"binary")

        async def closed() -> bool:
            return not server.server_state.connections

        # Within until's 5 s, where uvicorn waits 10 s.
        await until(closed)
        link.ws.transport.abort()


async def test_a_device_that_connects_too_often_is_told_when_to_try_again(make_cloud) -> None:
    cloud = await make_cloud(devices={"connection_rate": {"limit": 2, "period": 60}})
    _, _, device = await registered(cloud)
    _, _, other = await registered(cloud)
    async with served(cloud) as at:
        access_token = await token(cloud, device)
        for _ in range(2):
            async with linked(at, access_token) as link:
                await link.open()
        # Counted for the device, whatever its token.
        refusal = await refused(at, await token(cloud, device))
        assert refusal.status == 429
        assert refusal.headers["content-type"] == "application/problem+json"
        assert refusal.body["status"] == 429
        # Two a minute: the next in 30 s, in whole seconds, none of them early.
        retry_after = refusal.headers["retry-after"]
        assert 25 <= int(retry_after) <= 30
        assert refusal.body["detail"] == f"over the rate: retry after {retry_after} s"
        # Each device counts on its own.
        async with linked(at, await token(cloud, other)) as link:
            await link.open()


async def test_a_replica_that_takes_no_more_connections_says_when_to_try_again(
    make_cloud,
) -> None:
    cloud = await make_cloud(devices={"link": {"connect_rate": 0.01, "connect_burst": 2}})
    _, _, device = await registered(cloud)
    async with served(cloud) as at:
        access_token = await token(cloud, device)
        for _ in range(2):
            async with linked(at, access_token) as link:
                await link.open()
        refusal = await refused(at, access_token)
        assert refusal.status == 503
        assert refusal.headers["content-type"] == "application/problem+json"
        # One a hundred seconds: the next in 100 s.
        assert 95 <= int(refusal.headers["retry-after"]) <= 100


def forged(cloud: Cloud, device: Device) -> str:
    """A token as the cloud's, for ``device``, but for its signature."""
    header, claims, _ = signed(cloud, device).split(".")
    signature = base64.urlsafe_b64encode(bytes(64)).rstrip(b"=").decode()
    return f"{header}.{claims}.{signature}"


async def test_attempts_without_a_valid_token_lock_no_device_out(make_cloud) -> None:
    cloud = await make_cloud(
        devices={
            "connection_rate": {"limit": 1, "period": 60},
            "link": {"connect_rate": 0.01, "connect_burst": 2},
        }
    )
    _, _, eager = await registered(cloud)
    _, _, device = await registered(cloud)
    async with served(cloud) as at:
        eager_token = await token(cloud, eager)
        async with linked(at, eager_token) as link:
            await link.open()
        # Past its own rate, however often it tries.
        for _ in range(10):
            assert (await refused(at, eager_token)).status == 429
        for access_token in (None, "not-a-token", forged(cloud, device)) * 10:
            assert (await refused(at, access_token)).status == 401
        # None of them spent what the replica takes: it takes the second of its two.
        async with linked(at, await token(cloud, device)) as link:
            await link.open()


async def test_a_device_whose_connections_cannot_be_counted_is_told_to_try_again(
    make_cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis gone as the device's connection is counted (docs/decisions/0027-rates-without-
    redis.md)."""
    outage = Outage(monkeypatch)
    cloud = await make_cloud()
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)
    async with served(cloud) as at:
        await outage.cut()
        try:
            refusal = await refused(at, access_token)
        finally:
            await outage.mend()
    assert refusal.status == 503
    assert refusal.headers["content-type"] == "application/problem+json"
    assert refusal.body["status"] == 503
    # After its backoff: Redis says nothing of when it will count again.
    assert "retry-after" not in refusal.headers
    assert "Exception in ASGI application" not in caplog.text


@pytest.mark.parametrize("wrong", ["key", "credentials"])
async def test_a_device_whose_connections_are_counted_wrong_is_answered_as_the_api_answers(
    make_cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, wrong: str
) -> None:
    """Not an outage, which waiting does not mend: the rate's key holding what no count reads,
    or Redis refusing the cloud's credentials. 500, and the error logged, as the API answers
    a failure of its own (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    outage = Outage(monkeypatch)
    cloud = await make_cloud()
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)
    if wrong == "key":
        await cloud.redis("HSET", CONNECTION_RATE_PREFIX + str(device.id), "due", "0")
    else:
        await outage.misconfigure()
    async with served(cloud) as at:
        refusal = await refused(at, access_token)
    assert refusal.status == 500
    assert refusal.headers["content-type"] == "application/problem+json"
    assert refusal.body["status"] == 500
    assert "a device's connection could not be opened" in caplog.text
    assert "Exception in ASGI application" not in caplog.text


async def test_a_connection_that_fails_to_open_is_answered_as_the_api_answers(
    cloud, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)

    async def failing(*args: object) -> None:
        raise RuntimeError("the registry failed")

    monkeypatch.setattr(PostgresTransaction, "device", failing)
    async with served(cloud) as at:
        refusal = await refused(at, access_token)
    assert refusal.status == 500
    assert refusal.headers["content-type"] == "application/problem+json"
    assert refusal.body["status"] == 500
    assert "a device's connection could not be opened" in caplog.text
    assert "Exception in ASGI application" not in caplog.text


@pytest.mark.parametrize(
    "kind", ["pings", "pongs", "a fragment of 1,023 bytes", "a flood of continuations"]
)
async def test_frames_that_break_the_link_s_rules_close_the_connection(
    make_cloud, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Pings and unsolicited Pongs past two ping intervals of them, each rounded up to a whole
    second, and one more (since 3.11), and a fragment under 1 KiB that is not its message's
    last (Messages, Frames, since 3.4)."""
    caplog.set_level(logging.INFO)
    # The allowance comes back no faster than the test runs.
    monkeypatch.setattr(websocket, "PINGS_A_SECOND", 1e-3)
    cloud = await make_cloud(devices={"link": {"ping_interval": 2}})
    _, _, device = await registered(cloud)
    async with served(cloud) as at, linked(at, await token(cloud, device)) as link:
        await link.open()
        match kind:
            case "pings" | "pongs":
                send = link.ws.ping if kind == "pings" else link.ws.pong
                # 2 x 2 + 1 at an interval of 2 s.
                for _ in range(5):
                    await send()
                await link.say({"type": "ping", "received": 0})
                assert (await link.hear())["type"] == "pong"
                await send()
            case "a fragment of 1,023 bytes":
                await link.ws.send(["{" + " " * (KIB - 2), "}"])
            case "a flood of continuations":
                await link.ws.send(["{" + " " * (KIB - 1), *[""] * 1000, "}"])
        assert await link.ended() == 1008
        await until(lambda: _ended_as(caplog, ["flooded"]))


async def test_text_that_is_no_utf_8_closes_the_connection(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """With 1007, as WebSocket fails a connection over it (RFC 6455, 8.1), and as no error of
    the cloud's: uvicorn would log one, with a traceback. The session ends with it (Messages,
    Validation, since 3.5)."""
    caplog.set_level(logging.INFO)
    _, _, device = await registered(cloud)
    async with served(cloud) as at, linked(at, await token(cloud, device)) as link:
        await link.open()
        # Below websockets' own check.
        link.ws.protocol.send_text(b"\xff")
        link.ws.send_data()
        assert await link.ended() == 1007
        await until(lambda: _ended_as(caplog, ["invalid_text"]))
    assert [each.getMessage() for each in caplog.records if each.levelno >= logging.ERROR] == []


# A key that masks nothing, for frames written whole below the client.
MASK = bytes(4)


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(b"\x81\x00", id="unmasked"),  # RFC 6455, 5.1
        pytest.param(b"\xc1\x80" + MASK, id="a reserved bit"),  # 5.2
        pytest.param(b"\x83\x80" + MASK, id="an opcode undefined"),  # 5.2
        pytest.param(b"\x80\x80" + MASK, id="a continuation of nothing"),  # 5.4
        pytest.param(b"\x09\x80" + MASK, id="a ping fragmented"),  # 5.5
        pytest.param(b"\x89\xfe\x00\x7e" + MASK + bytes(126), id="a ping of 126 bytes"),  # 5.5
    ],
)
async def test_a_frame_past_websockets_own_rules_closes_the_connection(
    cloud, caplog: pytest.LogCaptureFixture, frame: bytes
) -> None:
    """With 1002, as WebSocket fails a connection over it (RFC 6455, 7.4.1), and as no error of
    the cloud's. The session ends with it (Messages, Validation, since 3.6)."""
    caplog.set_level(logging.INFO)
    _, _, device = await registered(cloud)
    async with served(cloud) as at, linked(at, await token(cloud, device)) as link:
        await link.open()
        # Below the client's own checks.
        link.ws.transport.write(frame)
        assert await link.ended() == 1002
        await until(lambda: _ended_as(caplog, ["invalid_frame"]))
    assert [each.getMessage() for each in caplog.records if each.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(
    ("code", "ended"),
    [
        (1002, "invalid_frame"),
        (1007, "invalid_text"),
        (1008, "flooded"),
        (1009, "too_big"),
        (1000, "closed"),
        (1001, "closed"),
    ],
)
async def test_the_devices_own_close_ends_the_session_as_the_clouds_would(
    cloud, caplog: pytest.LogCaptureFixture, code: int, ended: str
) -> None:
    """A device fails the connection with the same codes, over what the cloud sent, and both
    sides end the session (Messages: Validation, Sizes and Frames, since 3.6); any other close
    leaves it to resume (Resuming a session)."""
    caplog.set_level(logging.INFO)
    _, _, device = await registered(cloud)
    async with served(cloud) as at:
        async with linked(at, await token(cloud, device)) as link:
            answer = await link.open()
            await link.ws.close(code)
        await until(lambda: _ended_as(caplog, [ended]))
        async with linked(at, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0))
            assert (await link.hear())["resumed"] is (ended == "closed")


# Resuming a session.


def resuming(answer: dict[str, Any], received: int, **changes: Any) -> dict[str, Any]:
    """A hello that resumes the session that the cloud's ``answer`` opened, whose device
    received up to ``received``."""
    return hello(resume={"session": answer["session"], "received": received}, **changes)


def why_new(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Why each resume that failed got a new session."""
    return [
        each.why  # type: ignore[attr-defined]
        for each in caplog.records
        if each.getMessage() == "a device's session could not be resumed: it gets a new one"
    ]


async def heard_to_the_close(link: Link) -> tuple[list[dict[str, Any]], int | None]:
    """What the cloud said until it closed the connection, and its close code."""
    heard = []
    async with asyncio.timeout(WAIT):
        try:
            while True:
                heard.append(json.loads(await link.ws.recv()))
        except ConnectionClosed as closed:
            return heard, None if closed.rcvd is None else closed.rcvd.code


async def test_a_session_resumes_with_what_its_device_did_not_receive(cloud) -> None:
    """The cloud sends again what the device did not receive, and says what it handled of the
    device's (Resuming a session)."""
    _, _, device = await registered(cloud)
    async with served(cloud) as at:
        async with linked(at, await token(cloud, device)) as link:
            answer = await link.open()
            await link.say({"type": "device.changed", "seq": 1})
            error = await link.hear()
            assert error["reply_to"] == 1
        # As if the error was lost on the way.
        async with linked(at, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0))
            resumed = await link.hear()
            assert (resumed["session"], resumed["resumed"], resumed["received"]) == (
                answer["session"],
                True,
                1,
            )
            assert await link.hear() == error
            await link.say({"type": "ping", "received": 1})
            assert await link.hear() == {"type": "pong", "received": 1}


@pytest.mark.parametrize("how", ["removed", "home deleted"])
async def test_a_removed_device_s_session_goes_with_it(cloud, how: str) -> None:
    """Removed from its home, or with its home, a device resumes nothing, and the cloud keeps
    nothing that was sent to it, even while no connection holds its session (ADR-0013)."""
    tokens, home, device = await registered(cloud)
    record = f"{SESSION_PREFIX}{device.id}"

    async def parked() -> bool:
        return await cloud.redis("HGET", record, "owner") == b""

    async with served(cloud) as at:
        async with linked(at, await token(cloud, device)) as link:
            await link.open()
        # Its connection lost, its session waits for it to resume.
        await until(parked)
        if how == "removed":
            removed = await cloud.http.delete(
                f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
            )
            assert removed.status_code == 204
        else:
            await home_deleted(cloud, home)
    assert await cloud.redis("EXISTS", record) == 0


@pytest.mark.parametrize("elsewhere", [False, True], ids=["here", "elsewhere"])
async def test_a_session_resumed_while_its_connection_holds_it_is_taken_over(
    make_cloud, elsewhere: bool
) -> None:
    """The older connection hands the session over, then closes with 4000 and no bye; the
    newer sends what the device did not receive (Resuming a session, since 3.7)."""
    first = await make_cloud()
    second = await make_cloud(keys=first.keys) if elsewhere else first
    _, _, device = await registered(first)
    async with contextlib.AsyncExitStack() as stack:
        here = await stack.enter_async_context(served(first))
        there = await stack.enter_async_context(served(second)) if elsewhere else here
        older = await stack.enter_async_context(linked(here, await token(first, device)))
        answer = await older.open()
        await older.say({"type": "device.changed", "seq": 1})
        error = await older.hear()
        newer = await stack.enter_async_context(linked(there, await token(first, device)))
        await newer.say(resuming(answer, 0))
        assert await heard_to_the_close(older) == ([], 4000)
        resumed = await newer.hear()
        assert (resumed["session"], resumed["resumed"], resumed["received"]) == (
            answer["session"],
            True,
            1,
        )
        assert await newer.hear() == error


async def test_only_its_device_resumes_a_session_under_the_registration_it_began_with(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Another device gets a new session, and so does the device set up again: its removal
    forgot its session, which the registration it began under keeps from it besides (SEC-6)."""
    caplog.set_level(logging.INFO)
    tokens, home, device = await registered(cloud)
    other = Device()
    await cloud.add_device(tokens, home, other)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as at:
        async with linked(at, await token(cloud, device)) as link:
            answer = await link.open()
        async with linked(at, await token(cloud, other)) as link:
            await link.say(resuming(answer, 0))
            assert (await link.hear())["resumed"] is False
        assert (await cloud.http.delete(path, headers=bearer(tokens))).status_code == 204
        await cloud.add_device(tokens, home, device)
        async with linked(at, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0))
            assert (await link.hear())["resumed"] is False
    assert why_new(caplog) == ["gone", "gone"]


async def test_a_session_is_kept_for_resume_window(make_cloud, caplog) -> None:
    caplog.set_level(logging.INFO)
    cloud = await make_cloud(devices={"link": {"resume_window": 0.3}})
    _, _, device = await registered(cloud)
    async with served(cloud) as at:
        async with linked(at, await token(cloud, device)) as link:
            answer = await link.open()
        await asyncio.sleep(0.5)
        async with linked(at, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0))
            assert (await link.hear())["resumed"] is False
    assert why_new(caplog) == ["gone"]


# A request to upgrade to what uvicorn does not serve, HTTP/2 over plain TCP.
UNSUPPORTED_UPGRADE = (
    f"GET {PATH} HTTP/1.1\r\nHost: cloud.test\r\nConnection: Upgrade\r\nUpgrade: h2c\r\n\r\n"
).encode()
# A port past 65,535, which httptools' URL parser refuses (tried 2026-11-22).
INVALID_URL = b"GET http://cloud.test:65536/ HTTP/1.1\r\nHost: cloud.test\r\n\r\n"


async def answered(server: ApiServer, request: bytes) -> bytes:
    """The status line that ``server`` answers ``request`` with, sent as it is."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port(server))
    try:
        writer.write(request)
        async with asyncio.timeout(WAIT):
            return await reader.readuntil(b"\r\n")
    finally:
        writer.close()


@pytest.mark.parametrize("access_log", [False, True])
async def test_handshakes_are_logged_as_requests_are(
    make_cloud, caplog: pytest.LogCaptureFixture, access_log: bool
) -> None:
    caplog.set_level(logging.INFO)
    cloud = await make_cloud(api={"access_log": access_log})
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)
    async with running(cloud) as server:
        at = url(server)
        caplog.clear()
        for refused_token in (None, "not-a-token", forged(cloud, device)):
            await refused(at, refused_token)
        # Nor does a major that the cloud no longer speaks, or does not speak yet.
        base = f"ws://127.0.0.1:{port(server)}/device"
        assert (await refused(f"{base}/v1/link", None)).status == 410
        assert (await refused(f"{base}/v{LINK_VERSION[0] + 1}/link", None)).status == 403
        # Nor does a request that uvicorn cannot parse, or upgrade, a URL whose port httptools
        # refuses as uvicorn's callback parses it among them.
        for request in (b"NOT HTTP\r\n\r\n", INVALID_URL, UNSUPPORTED_UPGRADE):
            assert (await answered(server, request)).startswith(b"HTTP/1.1 ")
        # A refusal writes nothing of its own: a flood of them would write lines for each.
        refusals = [each.getMessage() for each in caplog.records]
        if access_log:
            assert sum('"WebSocket /device/v3/link" 401' in line for line in refusals) == 3
            assert sum('"WebSocket /device/v1/link" 410' in line for line in refusals) == 1
            assert sum('"WebSocket /device/v4/link" 403' in line for line in refusals) == 1
            assert "Invalid HTTP request received." in refusals
            assert "Unsupported upgrade request." in refusals
        else:
            assert refusals == []
        async with linked(at, access_token) as link:
            await link.open()
    handshakes = [
        each.getMessage() for each in caplog.records if '"WebSocket ' in each.getMessage()
    ]
    assert len(handshakes) == (6 if access_log else 0), handshakes
    warnings = [each for each in caplog.records if each.levelno >= logging.WARNING]
    invalid = "Invalid HTTP request received."
    unserved = [invalid, invalid, "Unsupported upgrade request."]
    assert [each.getMessage() for each in warnings] == (unserved if access_log else [])
    # A peer's error, with no traceback of the server's.
    assert not any(each.exc_info for each in warnings)


class Failed(Exception):
    """An error of the server's own code."""


@pytest.mark.parametrize("access_log", [False, True])
async def test_a_request_that_the_server_fails_to_parse_is_logged_with_its_error(
    make_cloud, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, access_log: bool
) -> None:
    """uvicorn logs it as a request that cannot be served, as httptools gives the error of
    one of uvicorn's callbacks as its own (httptools 0.9.0, parser.pyx)."""

    def failing(protocol: object, url: bytes) -> None:
        raise Failed

    caplog.set_level(logging.INFO)
    monkeypatch.setattr(HttpToolsProtocol, "on_url", failing)
    cloud = await make_cloud(api={"access_log": access_log})
    async with running(cloud) as server:
        caplog.clear()
        assert (await answered(server, b"GET / HTTP/1.1\r\nHost: cloud.test\r\n\r\n")).startswith(
            b"HTTP/1.1 400 "
        )
    [logged] = [
        each for each in caplog.records if each.getMessage() == "Invalid HTTP request received."
    ]
    assert logged.exc_info is not None
    assert isinstance(logged.exc_info[1], httptools.HttpParserCallbackError)
    assert isinstance(logged.exc_info[1].__context__, Failed)


# Updates (the cloud link 3.8: Updates, Update required; the app API 1.10).


@contextlib.asynccontextmanager
async def kept(cloud: Cloud) -> AsyncIterator[Updates]:
    """The lowests that ``cloud`` allows, as an operator's ``ai-cloud lowest`` changes them."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield Updates(engine, link=LINK_VERSION)
    finally:
        await engine.dispose()


async def handled(link: Link, seq: int) -> None:
    """Wait for the cloud to have handled the device's messages up to ``seq``: a ping is
    answered as it comes, with the last number handled."""
    async with asyncio.timeout(WAIT):
        while True:
            await link.say({"type": "ping", "received": 0})
            if (await link.hear())["received"] >= seq:
                return
            await asyncio.sleep(0.01)


REPORTED = {
    "channel": "beta",
    "automatic": True,
    "available": "0.5.0",
    "install": {"version": "0.5.0", "state": "failed", "progress": 30, "error": "rolled_back"},
}


async def test_a_device_s_updates_are_kept_and_the_app_reads_them(cloud) -> None:
    tokens, home, device = await registered(cloud)
    before = await shown(cloud, tokens, home, device)
    assert "update" not in before  # until its first hello
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            # Fields that the cloud does not know are neither kept nor served (SEC-14).
            await link.open(
                update={
                    **REPORTED,
                    "install": {**REPORTED["install"], "stage": "verifying"},
                    "rollout": 7,
                }
            )
            seen = await shown(cloud, tokens, home, device)
            assert seen["update"] == {"required": False, **REPORTED}
            # Whole: a device.changed's replaces it.
            await link.say({"type": "device.changed", "seq": 1, "update": {"channel": "stable"}})
            await handled(link, 1)
            seen = await shown(cloud, tokens, home, device)
            assert seen["update"] == {"required": False, "channel": "stable"}
            listed = await cloud.http.get(
                f"/app/v1/homes/{home['id']}/devices", headers=bearer(tokens)
            )
            [item] = conforms(listed, "device_list")["devices"]
            assert item["update"] == seen["update"]
            # The etag does not change with it.
            assert seen["etag"] == before["etag"]
        # A hello that reports none keeps none.
        async with linked(url, await token(cloud, device)) as link:
            await link.open()
            assert (await shown(cloud, tokens, home, device))["update"] == {"required": False}
    # Kept as SQL's NULL, which a query for the devices that reported finds absent.
    statement = "SELECT update_report IS NULL FROM devices.devices WHERE id = :id"
    assert await cloud.sql(statement, id=device.id) == [(True,)]


async def test_a_session_before_3_8_keeps_no_updates_from_device_changed(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        assert (await link.open(protocol="3.7"))["protocol"] == "3.7"
        await link.say({"type": "device.changed", "seq": 1, "update": REPORTED})
        await handled(link, 1)
        assert (await shown(cloud, tokens, home, device))["update"] == {"required": False}


STABLE_ONLY = {"channel": "stable"}


@pytest.mark.parametrize(
    ("lowest", "said", "given"),
    [
        pytest.param(
            ("set_software", "robot", "concept-v0", "0.5.0"), {}, STABLE_ONLY, id="software"
        ),
        pytest.param(("set_link", "3.8"), {"protocol": "3.7"}, {}, id="link"),
        pytest.param(
            ("set_software", "robot", "concept-v0", "0.0.1"),
            {"device": {"kind": "robot", "model": "concept-v0", "software": "v0.4.0"}},
            STABLE_ONLY,
            id="software that SemVer cannot read",
        ),
    ],
)
async def test_a_device_below_the_lowest_is_told_to_update_and_the_app_sees_it(
    cloud, lowest: tuple[str, ...], said: dict[str, Any], given: dict[str, Any]
) -> None:
    tokens, home, device = await registered(cloud)
    method, *arguments = lowest
    async with kept(cloud) as updates:
        await getattr(updates, method)(*arguments)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.say(hello(update={"channel": "stable"}, **said))
            assert await link.hear() == {"type": "bye", "reason": "update_required"}
            assert await link.ended() == 1000
        # What its hello said is kept, as any other's, and its update fields are given by
        # it, from a hello of 3.8 or later (the app API 1.23, Reading a home's devices).
        seen = await shown(cloud, tokens, home, device)
        assert seen["connected"] is False
        assert seen["update"] == {"required": True, **given}
        assert seen["model"] == "concept-v0"
        # Lowered, it is no longer required, and the device connects.
        async with kept(cloud) as updates:
            if method == "set_software":
                await updates.clear_software("robot", "concept-v0")
            else:
                await updates.clear_link("3")
        assert (await shown(cloud, tokens, home, device))["update"]["required"] is False
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**said)


# What a device of 3.9 reports of its updates, and what a session of 3.8 gives of it: no
# channels, and no install's waiting_for, which 3.9 added (the app API 1.23, Reading a home's
# devices: update).
WAITS = {
    "channel": "stable",
    "channels": ["stable", "beta"],
    "install": {"version": "0.8.0", "state": "waiting", "waiting_for": "idle"},
}
WAITS_OF_3_8 = {"channel": "stable", "install": {"version": "0.8.0", "state": "waiting"}}


@pytest.mark.parametrize(("minor", "given"), [(7, {}), (8, WAITS_OF_3_8)])
async def test_the_app_gives_a_device_s_update_by_its_latest_session(
    cloud, minor: int, given: dict[str, Any]
) -> None:
    """A device of 3.9 that resumes a session of before, which a cloud of before began: its
    update fields from a session of 3.8, with its channels and an install's waiting_for from
    one of 3.9, as its actions, so that the app shows and asks it nothing that its session
    cannot carry, until its new session (the app API 1.23, Reading a home's devices; the
    cloud link 3.18)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    record = f"{SESSION_PREFIX}{device.id}"
    said = {"protocol": "3.9", "update": WAITS}

    async def parked() -> bool:
        return await cloud.redis("HGET", record, "owner") == b""

    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            answer = await link.open(**said)
        await until(parked)
        # As a cloud of before kept it.
        await cloud.redis("HSET", record, "minor", str(minor))
        async with linked(url, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0, **said))
            resumed = await link.hear()
            assert (resumed["resumed"], resumed["protocol"]) == (True, f"3.{minor}")
            assert (await shown(cloud, tokens, home, device))["update"] == {
                "required": False,
                **given,
            }
            configuring = asked(cloud, tokens, path, "configureUpdates", {"automatic": True})
            problem(await configuring, 409, "device_unsupported")
            await link.say({"type": "ping", "received": 0})
            assert await link.hear() == {"type": "pong", "received": 0}
            assert await link.hear() == {"type": "bye", "reason": "newer_version"}
        presence = f"{PRESENCE_PREFIX}{device.id}"

        async def gone() -> bool:
            return await cloud.redis("EXISTS", presence) == 0

        # Gone, it still takes none, by its latest session: the cloud says so before whether
        # it is connected (Updating a device).
        await until(gone)
        configuring = asked(cloud, tokens, path, "configureUpdates", {"automatic": True})
        problem(await configuring, 409, "device_unsupported")
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**said)
            assert (await shown(cloud, tokens, home, device))["update"] == {
                "required": False,
                **WAITS,
                "actions": ACTIONS,
            }


async def test_while_required_a_device_s_update_is_given_by_its_latest_hello(cloud) -> None:
    """A required device has no session: its update fields and actions follow its latest
    hello, which the cloud refused and keeps (the app API 1.23, Reading a home's devices). An
    update request is judged by the actions that the app reads: the device takes it, and is
    not connected, for it installs that update by itself (1.11, Updating a device)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.8", update=STABLE_ONLY)
        assert "actions" not in (await shown(cloud, tokens, home, device))["update"]
        async with kept(cloud) as updates:
            await updates.set_software("robot", "concept-v0", "0.5.0")
        async with linked(url, await token(cloud, device)) as link:
            await link.say(hello(protocol="3.9", update=STABLE_ONLY))
            assert await link.hear() == {"type": "bye", "reason": "update_required"}
        seen = await shown(cloud, tokens, home, device)
        assert seen["update"] == {"required": True, **STABLE_ONLY, "actions": ACTIONS}
        installing = asked(cloud, tokens, path, "installUpdate", {"version": "0.8.0"})
        problem(await installing, 409, "device_not_connected")


async def test_a_raised_lowest_ends_the_sessions_it_refuses(make_cloud) -> None:
    cloud = await make_cloud(**QUICK)
    tokens, home, device = await registered(cloud)
    other = Device()
    await cloud.add_device(tokens, home, other)
    async with (
        served(cloud) as url,
        linked(url, await token(cloud, device)) as link,
        linked(url, await token(cloud, other)) as spared,
    ):
        await link.open()
        await spared.open(device={"kind": "robot", "model": "concept-v1", "software": "0.4.0"})
        async with kept(cloud) as updates:
            await updates.set_software("robot", "concept-v0", "0.4.1")
        assert await link.hear() == {"type": "bye", "reason": "update_required"}
        assert await link.ended() == 1000
        assert (await shown(cloud, tokens, home, device))["update"]["required"] is True
        # Another model's goes on.
        await spared.say({"type": "ping", "received": 0})
        assert await spared.hear() == {"type": "pong", "received": 0}
        assert (await shown(cloud, tokens, home, other))["update"]["required"] is False


@pytest.mark.parametrize("major", range(1, LINK_VERSION[0]))
async def test_a_major_that_the_cloud_no_longer_speaks_is_gone(cloud, major: int) -> None:
    async with running(cloud) as server:
        base = f"ws://127.0.0.1:{port(server)}"
        # Before any token: a device that old updates first.
        refusal = await refused(f"{base}/device/v{major}/link", None)
        assert refusal.status == 410
        assert refusal.headers["content-type"] == "application/problem+json"
        assert refusal.body == {
            "type": "about:blank",
            "title": "Gone",
            "status": 410,
            "detail": "This version of the cloud link is no longer spoken: update the device.",
        }


async def test_a_major_that_the_cloud_does_not_speak_yet_is_not_gone(cloud) -> None:
    async with running(cloud) as server:
        newer = f"ws://127.0.0.1:{port(server)}/device/v{LINK_VERSION[0] + 1}/link"
        assert (await refused(newer, None)).status == 403


# Update notices and requests (the cloud link 3.9, the app API 1.11).

ROBOT = {"kind": "robot", "model": "concept-v0", "software": "0.6.3"}
FOLLOWS = {"channel": "stable", "channels": ["stable", "beta"], "automatic": False}
ACTIONS = ["install", "cancel", "configure"]
# The notes of 0.8.0, as the update channels' examples/stable.json gives them.
NOTES = "https://github.com/trungnguyen278/ai-robot/releases/tag/v0.8.0"


def asked(
    cloud: Cloud, tokens: dict[str, Any], path: str, action: str, body: dict[str, Any] | None
) -> asyncio.Task[httpx2.Response]:
    """The app's request ``action``, of the device at ``path``, under way; with no body for
    ``None``."""
    request = cloud.http.post(f"{path}:{action}", json=body, headers=bearer(tokens))
    return asyncio.create_task(request)


@pytest.mark.parametrize("who", ["owner", "member"])
async def test_the_app_asks_a_device_to_update_through_its_control_channel(
    make_cloud, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    """By the owner or a member of the home, alike (the app API 1.18, Updating a device)."""
    cloud = await publishing(make_cloud, monkeypatch)
    tokens, home, device = await registered(cloud)
    if who == "member":
        owner, tokens = tokens, await cloud.sign_in("minh@example.com", "Minh")
        await cloud.join(tokens, home, owner)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(protocol="3.9", device=ROBOT, update=FOLLOWS)
        notice = {"type": "update.notice", "seq": 1, "channel": "stable", "version": "0.8.0"}
        assert await link.hear() == notice
        seen = await shown(cloud, tokens, home, device)
        assert seen["update"] == {"required": False, **FOLLOWS, "actions": ACTIONS}
        available = FOLLOWS | {"available": "0.8.0"}
        await link.say({"type": "device.changed", "seq": 1, "update": available})
        await handled(link, 1)
        seen = await shown(cloud, tokens, home, device)
        assert seen["update"] == {
            "required": False,
            **available,
            "notes": NOTES,
            "actions": ACTIONS,
        }
        # Installing: the device queues it.
        installing = asked(cloud, tokens, path, "installUpdate", {"version": "0.8.0"})
        assert await link.hear() == {"type": "update.install", "seq": 2, "version": "0.8.0"}
        waiting = {"version": "0.8.0", "state": "waiting", "waiting_for": "idle"}
        await link.say(
            {
                "type": "device.changed",
                "seq": 2,
                "reply_to": 2,
                "update": available | {"install": waiting},
            }
        )
        answer = await installing
        assert answer.status_code == 200, answer.text
        assert answer.headers["cache-control"] == "no-store"
        assert conforms(answer, "device")["update"] == {
            "required": False,
            **available,
            "install": waiting,
            "notes": NOTES,
            "actions": ACTIONS,
        }
        # Cancelling it, then configuring.
        cancelling = asked(cloud, tokens, path, "cancelUpdate", {"version": "0.8.0"})
        assert await link.hear() == {"type": "update.cancel", "seq": 3, "version": "0.8.0"}
        await link.say({"type": "device.changed", "seq": 3, "reply_to": 3, "update": available})
        answer = await cancelling
        assert answer.status_code == 200, answer.text
        assert "install" not in conforms(answer, "device")["update"]
        configuring = asked(cloud, tokens, path, "configureUpdates", {"automatic": True})
        assert await link.hear() == {"type": "update.configure", "seq": 4, "automatic": True}
        automatic = available | {"automatic": True}
        await link.say({"type": "device.changed", "seq": 4, "reply_to": 4, "update": automatic})
        answer = await configuring
        assert answer.status_code == 200, answer.text
        assert conforms(answer, "device")["update"]["automatic"] is True
        # A refusal is the device's.
        configuring = asked(cloud, tokens, path, "configureUpdates", {"channel": "nightly"})
        assert await link.hear() == {"type": "update.configure", "seq": 5, "channel": "nightly"}
        refusal = {"type": "error", "seq": 5, "reply_to": 5, "code": "unknown_channel"}
        await link.say(refusal | {"message": "the device cannot follow that channel"})
        body = problem(await configuring, 409, "unknown_channel")
        assert body["title"] == "Unknown channel"


async def test_a_request_that_reaches_no_device_is_answered_by_the_cloud(make_cloud) -> None:
    cloud = await make_cloud(devices={"device_answer_timeout": 0.3})
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"
    install = {"version": "0.8.0"}

    async def ask(tokens: dict[str, Any], body: dict[str, Any] = install) -> httpx2.Response:
        return await asked(cloud, tokens, path, "installUpdate", body)

    problem(await ask(family.outsider), 404)
    nowhere = f"{family.path}/devices/{uuid.uuid7()}:installUpdate"
    problem(await cloud.http.post(nowhere, json=install, headers=bearer(family.owner)), 404)
    problem(await ask(family.owner, {"version": "8"}), 400)
    problem(await asked(cloud, family.owner, path, "configureUpdates", {}), 400)
    # Before any hello, the cloud knows of no update that the device takes requests for.
    problem(await ask(family.owner), 409, "device_unsupported")
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.8", update=FOLLOWS)
            problem(await ask(family.second), 409, "device_unsupported")
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.9", device=ROBOT, update=FOLLOWS)
            asking = asyncio.create_task(ask(family.owner))
            assert (await link.hear())["type"] == "update.install"
            problem(await asking, 504)
            # An error that the app API does not name.
            asking = asyncio.create_task(ask(family.owner))
            assert (await link.hear())["seq"] == 2
            refusal = {"type": "error", "seq": 1, "reply_to": 2, "code": "internal"}
            await link.say(refusal | {"message": "the device failed"})
            problem(await asking, 502)
            # A device that answers not_supported takes none.
            asking = asyncio.create_task(ask(family.owner))
            assert (await link.hear())["seq"] == 3
            refusal = {"type": "error", "seq": 2, "reply_to": 3, "code": "not_supported"}
            await link.say(refusal | {"message": "no"})
            problem(await asking, 409, "device_unsupported")
        await until(lambda: _disconnected(cloud, family.owner, family.home, device))
        problem(await ask(family.owner), 409, "device_not_connected")
        # A device of 3.9 that does not update itself takes none, connected or not.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.9", device=ROBOT)
            problem(await ask(family.owner), 409, "device_unsupported")
        await until(lambda: _disconnected(cloud, family.owner, family.home, device))
        problem(await ask(family.owner), 409, "device_unsupported")


# Each reply that the replica holding a session sends back, as the app reads it.
REPLIES = [
    (Reply.UPDATE_UNAVAILABLE, 409, "update_unavailable"),
    (Reply.UPDATE_IN_PROGRESS, 409, "update_in_progress"),
    (Reply.UNKNOWN_CHANNEL, 409, "unknown_channel"),
    (Reply.UNSUPPORTED, 409, "device_unsupported"),
    (Reply.NOT_CONNECTED, 409, "device_not_connected"),
    (Reply.FAILED, 502, None),
]
# Those that a request to open set-up can get (the app API 1.19, Opening set-up).
SETUP_REPLIES = [
    (Reply.UNSUPPORTED, 409, "device_unsupported"),
    (Reply.NOT_CONNECTED, 409, "device_not_connected"),
    (Reply.FAILED, 502, None),
]
# Each request that the cloud relays as an update request, its body, a hello whose device it
# asks, and the replies that it can get: NOT_CONNECTED when the session that the presence
# names stops sending before the request reaches it (the review of #81).
RELAYED = [
    pytest.param(
        "installUpdate",
        {"version": "0.8.0"},
        {"protocol": "3.9", "update": FOLLOWS},
        REPLIES,
        id="installUpdate",
    ),
    pytest.param(
        "openSetup",
        None,
        {"protocol": "3.16", "setup": {"open": False}},
        SETUP_REPLIES,
        id="openSetup",
    ),
]


@pytest.mark.parametrize(("action", "body", "said", "replies"), RELAYED)
async def test_each_reply_reaches_the_app_as_the_app_api_names_it(
    cloud,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: dict[str, Any] | None,
    said: dict[str, Any],
    replies: list[tuple[Reply, int, str | None]],
) -> None:
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(device=ROBOT, **said)
        for reply, status, code in replies:

            async def replied(*_: Any, reply: Reply = reply) -> Replied:
                return Replied(reply, sent=True)

            monkeypatch.setattr(Links, "ask", replied)
            problem(await asked(cloud, tokens, path, action, body), status, code)


@pytest.mark.parametrize(("action", "body", "said", "replies"), RELAYED)
async def test_a_device_that_leaves_its_home_before_it_is_read_back_is_not_found(
    cloud,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: dict[str, Any] | None,
    said: dict[str, Any],
    replies: list[tuple[Reply, int, str | None]],
) -> None:
    """Once the cloud has sent a request, it answers with the device's answer or a 5xx, but
    for 404 when the device left the home before the cloud read it back, never
    device_not_connected (the app API 1.13, Updating a device; 1.19, Opening set-up)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"

    async def answered_then_removed(*_: Any) -> Replied:
        assert (await cloud.http.delete(path, headers=bearer(tokens))).status_code == 204
        return Replied(Reply.CHANGED, sent=True)

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(device=ROBOT, **said)
        monkeypatch.setattr(Links, "ask", answered_then_removed)
        problem(await asked(cloud, tokens, path, action, body), 404)


# Each request that counts against the rates of the requests relayed, its body, and a hello
# whose device takes it (the app API 1.22, How often a device is asked).
COUNTED = [
    pytest.param(
        "installUpdate",
        {"version": "0.8.0"},
        {"protocol": "3.9", "update": FOLLOWS},
        id="installUpdate",
    ),
    pytest.param(
        "cancelUpdate", {"version": "0.8.0"}, {"protocol": "3.9", "update": FOLLOWS}, id="cancel"
    ),
    pytest.param(
        "configureUpdates",
        {"automatic": True},
        {"protocol": "3.9", "update": FOLLOWS},
        id="configureUpdates",
    ),
    pytest.param("openSetup", None, {"protocol": "3.16", "setup": {"open": False}}, id="setup"),
    pytest.param(
        "configureDropIn", {"on": True}, {"protocol": "3.15", "drop_in": {"on": False}}, id="on"
    ),
]


def over_the_rate(response: httpx2.Response, retry_after: str) -> None:
    problem(response, 429)
    assert response.headers["retry-after"] == retry_after


async def free(cloud: Cloud, prefix: str) -> None:
    """Let the rates of ``prefix`` have room again, as time would."""
    await cloud.redis("DEL", *await cloud.redis("KEYS", prefix + "*"))


@pytest.mark.parametrize(("action", "body", "said"), COUNTED)
async def test_a_relayed_request_counts_against_both_rates_or_neither(
    make_cloud,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    body: dict[str, Any] | None,
    said: dict[str, Any],
) -> None:
    """Past the account's rate or the device's, 429 with Retry-After in whole seconds, and the
    device is asked nothing; a request that either refuses counts for neither (the app API
    1.22, How often a device is asked)."""
    relay_rate = {"limit": 2, "period": 60}  # one every 30 s
    device_relay_rate = {"limit": 3, "period": 1080}  # one every 360 s
    cloud = await make_cloud(
        devices={"relay_rate": relay_rate, "device_relay_rate": device_relay_rate}
    )
    await turned(cloud, True)
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"
    sent: list[DeviceRequest] = []

    async def changed(*asked: Any, **_: Any) -> Replied:
        sent.append(asked[-1])
        return Replied(Reply.CHANGED, sent=True)

    async def ask(tokens: dict[str, Any]) -> httpx2.Response:
        return await asked(cloud, tokens, path, action, body)

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(device=ROBOT, **said)
        monkeypatch.setattr(Links, "ask", changed)
        assert [(await ask(family.owner)).status_code for _ in range(2)] == [200, 200]
        # The owner's rate refuses, so the device's counts nothing...
        over_the_rate(await ask(family.owner), "30")
        # ...and takes a member's request, its third.
        assert (await ask(family.member)).status_code == 200
        # Then it refuses, whoever asks, so the member's rate counts nothing...
        over_the_rate(await ask(family.member), "360")
        over_the_rate(await ask(family.second), "360")
        assert len(sent) == 3
        # ...and takes the member's second once the device's has room again.
        await free(cloud, DEVICE_RELAY_RATE_PREFIX)
        assert (await ask(family.member)).status_code == 200
        over_the_rate(await ask(family.member), "30")
    assert len(sent) == 4


async def test_what_the_cloud_answers_itself_counts_for_no_rate(make_cloud) -> None:
    """The roles' problems, device_unsupported and device_not_connected come before the rates,
    and count for neither (the app API 1.22, How often a device is asked)."""
    cloud = await make_cloud(
        devices={
            "relay_rate": {"limit": 1, "period": 60},
            "device_answer_timeout": 0.3,
        }
    )
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"

    async def ask(tokens: dict[str, Any]) -> httpx2.Response:
        return await asked(cloud, tokens, path, "openSetup", None)

    problem(await ask(family.outsider), 404)
    problem(await ask(family.owner), 409, "device_unsupported")
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.16", device=ROBOT, setup={"open": False})
        await until(lambda: _disconnected(cloud, family.owner, family.home, device))
        problem(await ask(family.owner), 409, "device_not_connected")
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.16", device=ROBOT, setup={"open": False})
            # The first that the device is asked, which it does not answer in time.
            asking = asyncio.create_task(ask(family.owner))
            assert (await link.hear())["type"] == "setup.open"
            problem(await asking, 504)
            over_the_rate(await ask(family.owner), "60")


async def test_what_the_device_s_session_does_not_send_counts_for_no_rate(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that the device's session refuses at once, sending nothing, as not_connected
    or unsupported, counts for neither rate: the replica that holds it says so with its
    answer, and the one that asked gives the count back (the app API 1.22, How often a device
    is asked)."""
    cloud = await make_cloud(
        devices={
            "relay_rate": {"limit": 1, "period": 60},
            "device_relay_rate": {"limit": 2, "period": 1080},
        }
    )
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"
    sent: list[DeviceRequest] = []

    async def changed(*asked: Any, **_: Any) -> Replied:
        sent.append(asked[-1])
        return Replied(Reply.CHANGED, sent=True)

    async def ask(tokens: dict[str, Any]) -> httpx2.Response:
        return await asked(cloud, tokens, path, "openSetup", None)

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(protocol="3.16", device=ROBOT, setup={"open": False})
        refusals = [
            (Reply.NOT_CONNECTED, "device_not_connected"),
            (Reply.UNSUPPORTED, "device_unsupported"),
        ]
        for reply, code in refusals:
            with monkeypatch.context() as patched:
                patched.setattr(Session, "ask", lambda *_, reply=reply: reply)
                problem(await ask(family.owner), 409, code)
        # Both rates have their whole share still: the owner's one, and the device's two.
        monkeypatch.setattr(Links, "ask", changed)
        assert (await ask(family.owner)).status_code == 200
        over_the_rate(await ask(family.owner), "60")
        assert (await ask(family.member)).status_code == 200
        over_the_rate(await ask(family.second), "540")
    assert len(sent) == 2


async def test_turning_drop_in_off_is_never_refused_for_a_rate(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor does it count, so that a person of the home can stop at once anyone who hears the
    room (the app API 1.22, How often a device is asked)."""
    cloud = await make_cloud(devices={"relay_rate": {"limit": 2, "period": 60}})
    await turned(cloud, True)
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"
    sent: list[DeviceRequest] = []

    async def changed(*asked: Any, **_: Any) -> Replied:
        sent.append(asked[-1])
        return Replied(Reply.CHANGED, sent=True)

    async def turn(on: bool) -> httpx2.Response:
        return await asked(cloud, family.owner, path, "configureDropIn", {"on": on})

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(protocol="3.15", device=ROBOT, drop_in={"on": False})
        monkeypatch.setattr(Links, "ask", changed)
        assert (await turn(True)).status_code == 200
        assert [(await turn(False)).status_code for _ in range(3)] == [200] * 3
        assert (await turn(True)).status_code == 200
        over_the_rate(await turn(True), "30")
        assert (await turn(False)).status_code == 200
    assert [request.on for request in sent] == [True, False, False, False, True, False]


async def uncounted(*_: Any) -> float:
    raise RatesUnavailable("the rates cannot be counted now")


async def test_while_the_rates_cannot_count_a_relayed_request_reaches_nothing(
    cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """503 with no Retry-After, before the device is asked, and not logged
    (docs/decisions/0027-rates-without-redis.md)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    sent: list[DeviceRequest] = []

    async def changed(*asked: Any, **_: Any) -> Replied:
        sent.append(asked[-1])
        return Replied(Reply.CHANGED, sent=True)

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(device=ROBOT, protocol="3.16", setup={"open": False})
        monkeypatch.setattr(Links, "ask", changed)
        monkeypatch.setattr(RedisRateLimiter, "wait", uncounted)
        with caplog.at_level(logging.INFO):
            refused = await asked(cloud, tokens, path, "openSetup", None)
        problem(refused, 503)
        assert "retry-after" not in refused.headers
    assert sent == []
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert await cloud.redis("KEYS", RELAY_RATE_PREFIX + "*") == []


async def test_while_redis_cannot_be_reached_a_relayed_request_answers_503(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redis really gone, as the request reads the device's presence, before its rates, or
    once they have counted, as the cloud would relay it; or too slow to take it: 503 with no
    Retry-After, as while the rates cannot count, and the device is asked nothing. What Redis
    did not carry counts for no rate, once Redis can give it back
    (docs/decisions/0027-rates-without-redis.md)."""
    outage = Outage(monkeypatch)
    cloud = await make_cloud(devices={"relay_rate": {"limit": 1, "period": 60}})
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    counting = RedisRateLimiter.wait

    async def counted_then_cut(limiter: RedisRateLimiter, *subjects: str) -> float:
        waited = await counting(limiter, *subjects)
        await outage.cut()
        return waited

    async def slow(*_: Any) -> None:
        raise redis.exceptions.TimeoutError("Timeout reading from socket")

    async def changed(*_: Any, **__: Any) -> Replied:
        return Replied(Reply.CHANGED, sent=True)

    async def refused() -> None:
        try:
            answer = await asked(cloud, tokens, path, "openSetup", None)
        finally:
            await outage.mend()
        problem(answer, 503)
        assert "retry-after" not in answer.headers

    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(device=ROBOT, protocol="3.16", setup={"open": False})
        await outage.cut()
        await refused()
        with monkeypatch.context() as patched:
            patched.setattr(RedisRelay, "ask", slow)
            await refused()
        # The owner's one share, given back.
        with monkeypatch.context() as patched:
            patched.setattr(Links, "ask", changed)
            assert (await asked(cloud, tokens, path, "openSetup", None)).status_code == 200
        await free(cloud, RELAY_RATE_PREFIX)
        with monkeypatch.context() as patched:
            patched.setattr(RedisRateLimiter, "wait", counted_then_cut)
            await refused()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await link.hear()


async def test_update_requests_and_their_answers_cross_redis(cloud) -> None:
    client = redis.asyncio.Redis.from_url(cloud.redis_url)
    here, there = RedisRelay(client, uuid.uuid7()), RedisRelay(client, uuid.uuid7())
    heard_here, heard_there = here.listen(), there.listen()
    next_here = asyncio.create_task(anext(heard_here))
    next_there = asyncio.create_task(anext(heard_there))
    try:

        async def subscribed() -> bool:
            # The cloud listens on the requests too: each relay subscribes to both channels at
            # once, so its answers' channel tells that it hears the requests.
            mine = (f"{ANSWERS_PREFIX}{relay.address}" for relay in (here, there))
            return all(count == 1 for _, count in await client.pubsub_numsub(*mine))

        await until(subscribed)
        configure = DeviceRequest(CONFIGURE, automatic=False, channel="beta")
        relayed = Relayed(uuid.uuid7(), uuid.uuid7(), uuid.uuid7(), configure, here.address)
        # What the cloud did not write is skipped.
        # Every field of a request, with a type that is none's.
        whole = {
            "id": str(relayed.id),
            "device": str(relayed.device_id),
            "connection": str(relayed.connection),
            "asker": str(relayed.asker),
        }
        for junk in (
            "not JSON",
            "[]",
            json.dumps({"id": str(relayed.id)}),
            json.dumps(whole | {"request": {"type": "update.reboot"}}),
        ):
            await client.publish(REQUESTS, junk)
        await here.ask(relayed)
        # To every replica, its own too.
        async with asyncio.timeout(5):
            assert await next_there == relayed
            assert await next_here == relayed
        next_here = asyncio.create_task(anext(heard_here))
        next_there = asyncio.create_task(anext(heard_there))
        answers = f"{ANSWERS_PREFIX}{here.address}"
        await client.publish(answers, json.dumps({"id": "x"}))
        unsent = {"id": str(relayed.id), "reply": "unsupported", "sent": "no"}
        await client.publish(answers, json.dumps(unsent))
        await there.answer(relayed, Replied(Reply.UNSUPPORTED, sent=False))
        # To the replica that asked only, whether the device was asked too.
        async with asyncio.timeout(5):
            assert await next_here == Answered(relayed.id, Replied(Reply.UNSUPPORTED, sent=False))
        await asyncio.sleep(0.1)
        assert not next_there.done()
        # The answer of a replica that says nothing of it, of an older version, was sent.
        next_here = asyncio.create_task(anext(heard_here))
        older = {"id": str(relayed.id), "reply": "update_unavailable"}
        await client.publish(answers, json.dumps(older))
        async with asyncio.timeout(5):
            replied = Replied(Reply.UPDATE_UNAVAILABLE, sent=True)
            assert await next_here == Answered(relayed.id, replied)
    finally:
        next_here.cancel()
        next_there.cancel()
        await asyncio.gather(next_here, next_there, return_exceptions=True)
        await heard_here.aclose()
        await heard_there.aclose()
        await client.aclose()


@pytest.mark.parametrize(
    "request_",
    [
        {"type": "update.install", "version": 8},
        {"type": "update.configure", "automatic": "yes"},
        {"type": "update.configure", "channel": ["beta"]},
    ],
)
async def test_a_request_that_redis_carries_holds_the_types_that_the_cloud_wrote(
    request_: dict[str, Any],
) -> None:
    said = {
        "id": str(uuid.uuid7()),
        "device": str(uuid.uuid7()),
        "connection": str(uuid.uuid7()),
        "asker": str(uuid.uuid7()),
        "request": request_,
    }
    with pytest.raises(ValueError):
        _relayed(said)


# A device that lost its data (the cloud link 3.12).

DEFAULTS = {"channel": "stable", "channels": ["stable", "beta"], "automatic": True}
CHOSEN = DEFAULTS | {"channel": "beta", "automatic": False}
LOST = DEFAULTS | {"defaults": ["channel", "automatic"]}
# Its owner chose the channel only.
BETA = DEFAULTS | {"channel": "beta", "defaults": ["automatic"]}
# DEFAULTS, or LOST, as the app reads it.
SHOWN = {"required": False, **DEFAULTS, "actions": ACTIONS}


async def choices(cloud: Cloud, url: str, device: Device, **said: Any) -> Any:
    """The update's choices that the cloud's hello gives ``device``, whose hello says
    ``said``; None if it gives none."""
    async with linked(url, await token(cloud, device)) as link:
        answer = await link.open(**{"protocol": "3.12", "update": LOST, **said})
    return answer["choices"]["update"] if "choices" in answer else None


async def test_a_device_gets_back_the_choices_that_the_registry_keeps(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url:
        # Nothing kept, and defaults are never taken for the owner's.
        assert await choices(cloud, url, device) is None
        assert await choices(cloud, url, device) is None
        # One choice from a hello, which leaves the other a default.
        assert await choices(cloud, url, device, update=BETA) is None
        assert await choices(cloud, url, device) == {"channel": "beta"}
        # The app reads the device's report, its defaults, without their names.
        assert (await shown(cloud, tokens, home, device))["update"] == SHOWN
        # A hello without updates changes none, and one that names none gets none.
        async with linked(url, await token(cloud, device)) as link:
            assert "choices" not in await link.open(protocol="3.12")
        assert await choices(cloud, url, device) == {"channel": "beta"}
        assert await choices(cloud, url, device, update=DEFAULTS) is None
        # It held both as its owner's.
        assert await choices(cloud, url, device) == {"channel": "stable", "automatic": True}


async def test_a_device_changed_keeps_the_choices_that_it_does_not_name(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            assert "choices" not in await link.open(protocol="3.12", update=BETA)
            # Its owner turns its automatic updates off: the other stays as kept.
            off = DEFAULTS | {"automatic": False, "defaults": ["channel"]}
            await link.say({"type": "device.changed", "seq": 1, "update": off})
            await handled(link, 1)
            # Then it names both again, which changes neither.
            await link.say({"type": "device.changed", "seq": 2, "update": LOST})
            await handled(link, 2)
            assert (await shown(cloud, tokens, home, device))["update"] == SHOWN
        assert await choices(cloud, url, device) == {"channel": "beta", "automatic": False}
        assert await choices(cloud, url, device, update=BETA) == {"automatic": False}


async def test_the_choices_of_a_session_of_3_11_are_the_owner_s(cloud) -> None:
    _, _, device = await registered(cloud)
    async with served(cloud) as url:
        assert await choices(cloud, url, device, update=CHOSEN, protocol="3.11") is None
        assert await choices(cloud, url, device) == {"channel": "beta", "automatic": False}
        # It loses its data while it speaks 3.11, which names no default.
        assert await choices(cloud, url, device, update=DEFAULTS, protocol="3.11") is None
        assert await choices(cloud, url, device) == {"channel": "stable", "automatic": True}


async def test_a_device_s_choices_stay_as_its_home_changes_hands(cloud) -> None:
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    async with served(cloud) as url:
        assert await choices(cloud, url, device, update=CHOSEN) is None
        # Registered again into the home that holds it, as a device that lost its data is.
        issued = await cloud.challenge(family.owner, family.home)
        registration = device.registration(issued["challenge"], issued["server"])
        again = await cloud.register(family.owner, family.home, registration)
        assert again.status_code == 200, again.text
        transferred = await cloud.http.post(
            f"{family.path}:transfer",
            json={"to_member_id": family.ids["member"], "id_token": await cloud.id_token()},
            headers=bearer(family.owner),
        )
        assert transferred.status_code == 200, transferred.text
        assert await choices(cloud, url, device) == {"channel": "beta", "automatic": False}


async def test_a_device_removed_and_registered_again_gets_no_choices(cloud) -> None:
    tokens, home, device = await registered(cloud)
    async with served(cloud) as url:
        assert await choices(cloud, url, device, update=CHOSEN) is None
        assert await choices(cloud, url, device) == {"channel": "beta", "automatic": False}
        removed = await cloud.http.delete(
            f"/app/v1/homes/{home['id']}/devices/{device.id}", headers=bearer(tokens)
        )
        assert removed.status_code == 204
        await cloud.add_device(tokens, home, device)
        assert await choices(cloud, url, device) is None


# The Drop In setting (the cloud link 3.15, the app API 1.17, ADR-0027).

OFF_BY_DEFAULT = {"on": False, "default": True}


@contextlib.asynccontextmanager
async def switch(cloud: Cloud) -> AsyncIterator[DropIns]:
    """The service's switch of Drop In, as an operator's ``ai-cloud drop-in`` turns it."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        yield DropIns(engine, rooms=None)
    finally:
        await engine.dispose()


async def turned(cloud: Cloud, on: bool) -> None:
    async with switch(cloud) as drop_ins:
        await drop_ins.turn(on)


async def test_the_drop_in_examples_setting_runs_as_they_say(cloud) -> None:
    """The app's example of a Drop In and the cloud link's, as far as the setting goes: the
    owner reads the robot's, off, and turns it on through its control channel, then its
    privacy class and the switch take it away (the app API 1.17, the cloud link 3.15,
    examples/drop-in.json). drop_ins/test_drop_ins.py replays them whole."""
    app = steps("app", "drop-in.json")
    said = [step["message"] for step in steps("cloud", "drop-in.json") if "message" in step]
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    async with served(cloud) as url, linked(url, await token(cloud, device)) as link:
        await link.open(**said[0])
        # The switch is off, as it starts: the app sees no Drop In.
        assert "drop_in" not in await shown(cloud, tokens, home, device)
        # Its operator turns it on, which every replica reads at its next decision.
        await turned(cloud, True)
        seen = await shown(cloud, tokens, home, device)
        assert seen["drop_in"] == app[1]["message"]["drop_in"]
        turning = asked(cloud, tokens, path, "configureDropIn", app[2]["message"])
        assert await link.hear() == said[2]
        await link.say(said[3])
        answer = await turning
        assert answer.status_code == app[3]["status"], answer.text
        assert answer.headers["cache-control"] == "no-store"
        body = conforms(answer, "device")
        assert body["drop_in"] == app[3]["message"]["drop_in"]
        # The setting changes no etag.
        assert body["etag"] == seen["etag"]
        # Its owner's privacy class, as the device reports it.
        await link.say({"type": "device.changed", "seq": 2, "allowed_classes": ["informational"]})
        await handled(link, 2)
        assert (await shown(cloud, tokens, home, device))["drop_in"] == {
            "on": True,
            "allowed": False,
        }
        # Turned off, the app sees none again.
        await turned(cloud, False)
        assert "drop_in" not in await shown(cloud, tokens, home, device)


async def test_a_drop_in_is_set_as_the_app_api_allows(make_cloud) -> None:
    """Each refusal of :configureDropIn, in the app API's order: roles, then the switch and
    whether the device takes Drop Ins, then its connection, then its answer (the app API
    1.17, Dropping in)."""
    cloud = await make_cloud(devices={"device_answer_timeout": 0.3})
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"

    async def turn(tokens: dict[str, Any], on: bool = True) -> httpx2.Response:
        return await asked(cloud, tokens, path, "configureDropIn", {"on": on})

    # On and off, the owner's and the members' (the app API 1.18); nobody else's.
    problem(await turn(family.outsider), 404)
    nowhere = f"{family.path}/devices/{uuid.uuid7()}:configureDropIn"
    problem(await cloud.http.post(nowhere, json={"on": True}, headers=bearer(family.owner)), 404)
    problem(await asked(cloud, family.owner, path, "configureDropIn", {}), 400)
    problem(await asked(cloud, family.owner, path, "configureDropIn", {"on": "yes"}), 400)
    # The switch is off, as it starts.
    problem(await turn(family.owner), 409, "drop_in_unavailable")
    await turned(cloud, True)
    # Before any hello, the cloud knows of no Drop In that the device takes.
    problem(await turn(family.owner), 409, "drop_in_unavailable")
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.14", device=ROBOT, drop_in={"on": False})
            problem(await turn(family.owner), 409, "drop_in_unavailable")
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.15", device=ROBOT)
            problem(await turn(family.owner), 409, "drop_in_unavailable")
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.15", device=ROBOT, drop_in=OFF_BY_DEFAULT)
            # A member turns it off.
            turning = asyncio.create_task(turn(family.second, on=False))
            assert await link.hear() == {"type": "drop_in.configure", "seq": 1, "on": False}
            await link.say(
                {"type": "device.changed", "seq": 1, "reply_to": 1, "drop_in": {"on": False}}
            )
            answer = await turning
            assert answer.status_code == 200, answer.text
            assert conforms(answer, "device")["drop_in"]["on"] is False
            # And another member turns it on.
            turning = asyncio.create_task(turn(family.member))
            assert await link.hear() == {"type": "drop_in.configure", "seq": 2, "on": True}
            await link.say(
                {"type": "device.changed", "seq": 2, "reply_to": 2, "drop_in": {"on": True}}
            )
            answer = await turning
            assert answer.status_code == 200, answer.text
            assert conforms(answer, "device")["drop_in"]["on"] is True
            # No answer in time.
            turning = asyncio.create_task(turn(family.owner))
            assert (await link.hear())["seq"] == 3
            problem(await turning, 504)
            # A device that answers not_supported takes none.
            turning = asyncio.create_task(turn(family.owner))
            assert (await link.hear())["seq"] == 4
            refusal = {"type": "error", "seq": 3, "reply_to": 4, "code": "not_supported"}
            await link.say(refusal | {"message": "no"})
            problem(await turning, 409, "drop_in_unavailable")
            # An error that the app API does not name.
            turning = asyncio.create_task(turn(family.owner))
            assert (await link.hear())["seq"] == 5
            refusal = {"type": "error", "seq": 4, "reply_to": 5, "code": "internal"}
            await link.say(refusal | {"message": "the device failed"})
            problem(await turning, 502)
        await until(lambda: _disconnected(cloud, family.owner, family.home, device))
        problem(await turn(family.owner), 409, "device_not_connected")
        # Turned off, the switch refuses first.
        await turned(cloud, False)
        problem(await turn(family.owner), 409, "drop_in_unavailable")


async def given(cloud: Cloud, url: str, device: Device, drop_in: dict[str, Any]) -> Any:
    """The Drop In setting that the cloud's hello gives ``device``, whose hello reports
    ``drop_in``; None if it gives none."""
    async with linked(url, await token(cloud, device)) as link:
        answer = await link.open(protocol="3.15", device=ROBOT, drop_in=drop_in)
    return answer.get("choices", {}).get("drop_in")


async def test_a_device_gets_back_no_drop_in_setting(cloud) -> None:
    """The cloud keeps no Drop In setting to give back, and gives none, whatever the switch:
    a device that loses its data starts from off (the cloud link 3.18, Drop In; PRIV-1). The
    app sees the setting as the device last reported it, its default or not."""
    tokens, home, device = await registered(cloud)
    await turned(cloud, True)
    async with served(cloud) as url:
        assert await given(cloud, url, device, {"on": True}) is None
        assert await given(cloud, url, device, OFF_BY_DEFAULT) is None
        assert (await shown(cloud, tokens, home, device))["drop_in"]["on"] is False
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.15", device=ROBOT, drop_in={"on": False})
            await link.say({"type": "device.changed", "seq": 1, "drop_in": {"on": True}})
            await handled(link, 1)
        assert (await shown(cloud, tokens, home, device))["drop_in"]["on"] is True
        assert await given(cloud, url, device, OFF_BY_DEFAULT) is None


async def test_a_session_of_3_14_resumed_at_3_15_is_sent_no_drop_in_change(cloud) -> None:
    """A device of 3.15 whose session a cloud of 3.14 began, at the cloud's minor, resumes it
    with the same hello once the cloud speaks 3.15: the session keeps its minor (Resuming a
    session), so the app's change is refused with drop_in_unavailable, and the device is sent
    nothing (the cloud link 3.15, Drop In)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    record = f"{SESSION_PREFIX}{device.id}"
    said = {"protocol": "3.15", "device": ROBOT, "drop_in": OFF_BY_DEFAULT}

    async def parked() -> bool:
        return await cloud.redis("HGET", record, "owner") == b""

    await turned(cloud, True)
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            answer = await link.open(**said)
        await until(parked)
        # As a cloud of 3.14 kept it.
        await cloud.redis("HSET", record, "minor", str(DROP_IN_MINOR - 1))
        async with linked(url, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0, **said))
            resumed = await link.hear()
            assert (resumed["resumed"], resumed["protocol"]) == (True, f"3.{DROP_IN_MINOR - 1}")
            # The registry holds none of the hello's drop_in, which nothing in the session
            # could correct (the cloud link 3.18, A resuming hello).
            assert "drop_in" not in await shown(cloud, tokens, home, device)
            turning = asked(cloud, tokens, path, "configureDropIn", {"on": True})
            problem(await turning, 409, "drop_in_unavailable")
            # The next message that the device hears answers its own; then the session, below
            # both sides, ends once quiet (A session older than both sides).
            await link.say({"type": "ping", "received": 0})
            assert await link.hear() == {"type": "pong", "received": 0}
            assert await link.hear() == {"type": "bye", "reason": "newer_version"}
        # Its new session, of 3.15, takes it.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**said)
            seen = await shown(cloud, tokens, home, device)
            assert seen["drop_in"] == {"on": False, "allowed": False}


# Opening set-up (the app API 1.19, the cloud link 3.16).


async def test_a_device_opens_set_up_as_the_app_api_allows(make_cloud) -> None:
    """Each answer of :openSetup, in the app API's order: roles, then whether the device opens
    set-up on request, then its connection, then its answer; the owner's and the members'
    alike (the app API 1.19, Opening set-up; ADR-0028). The device's setup, as it last
    reported it, from a hello of 3.16 that carries it."""
    cloud = await make_cloud(devices={"device_answer_timeout": 0.3})
    family = await cloud.family()
    device = Device()
    await cloud.add_device(family.owner, family.home, device)
    path = f"{family.path}/devices/{device.id}"

    def open_setup(tokens: dict[str, Any]) -> asyncio.Task[httpx2.Response]:
        return asyncio.create_task(cloud.http.post(f"{path}:openSetup", headers=bearer(tokens)))

    async def setup() -> Any:
        return (await shown(cloud, family.owner, family.home, device)).get("setup")

    async def disconnected() -> bool:
        return await _disconnected(cloud, family.owner, family.home, device)

    problem(await open_setup(family.outsider), 404)
    nowhere = f"{family.path}/devices/{uuid.uuid7()}:openSetup"
    problem(await cloud.http.post(nowhere, headers=bearer(family.owner)), 404)
    # Before any hello, the cloud knows of no setup.
    problem(await open_setup(family.owner), 409, "device_unsupported")
    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.15", device=ROBOT, setup={"open": False})
            problem(await open_setup(family.owner), 409, "device_unsupported")
            assert await setup() is None
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.16", device=ROBOT)
            problem(await open_setup(family.member), 409, "device_unsupported")
            assert await setup() is None
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.16", device=ROBOT, setup={"open": False})
            before = await shown(cloud, family.owner, family.home, device)
            assert before["setup"] == {"open": False}
            # A member asks, then another again while set-up is open: the device answers the
            # same.
            for seq, tokens in ((1, family.second), (2, family.member)):
                opening = open_setup(tokens)
                assert await link.hear() == {"type": "setup.open", "seq": seq}
                opened = {"type": "device.changed", "seq": seq, "reply_to": seq}
                await link.say(opened | {"setup": {"open": True}})
                answer = await opening
                assert answer.status_code == 200, answer.text
                assert answer.headers["cache-control"] == "no-store"
                body = conforms(answer, "device")
                assert body["setup"] == {"open": True}
                # Set-up changes no etag.
                assert body["etag"] == before["etag"]
            # No answer in time.
            opening = open_setup(family.owner)
            assert (await link.hear())["seq"] == 3
            problem(await opening, 504)
            # A device that answers not_supported does not open set-up on request.
            opening = open_setup(family.owner)
            assert (await link.hear())["seq"] == 4
            refusal = {"type": "error", "seq": 3, "reply_to": 4, "code": "not_supported"}
            await link.say(refusal | {"message": "no"})
            problem(await opening, 409, "device_unsupported")
            # An error that the app API does not name.
            opening = open_setup(family.owner)
            assert (await link.hear())["seq"] == 5
            refusal = {"type": "error", "seq": 4, "reply_to": 5, "code": "internal"}
            await link.say(refusal | {"message": "the device failed"})
            problem(await opening, 502)
            # Set-up closes on the device.
            await link.say({"type": "device.changed", "seq": 5, "setup": {"open": False}})
            await handled(link, 5)
            assert await setup() == {"open": False}
        await until(disconnected)
        # As it last reported it.
        assert await setup() == {"open": False}
        problem(await open_setup(family.owner), 409, "device_not_connected")
        # One that does not open set-up on request is told so first, connected or not.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(protocol="3.16", device=ROBOT)
        await until(disconnected)
        problem(await open_setup(family.owner), 409, "device_unsupported")


async def test_a_session_of_3_15_resumed_at_3_16_shows_no_setup(cloud) -> None:
    """A device of 3.16 whose session a cloud of 3.15 began resumes it with the same hello,
    which says that set-up is closed: the session keeps its minor (Resuming a session), so it
    reports no setup and takes no setup.open, and the app sees none until a session of 3.16
    (ADR-0026)."""
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}/devices/{device.id}"
    record = f"{SESSION_PREFIX}{device.id}"
    said = {"protocol": "3.16", "device": ROBOT, "setup": {"open": False}}

    async def parked() -> bool:
        return await cloud.redis("HGET", record, "owner") == b""

    async with served(cloud) as url:
        async with linked(url, await token(cloud, device)) as link:
            answer = await link.open(**said)
            assert (await shown(cloud, tokens, home, device))["setup"] == {"open": False}
        await until(parked)
        # As a cloud of 3.15 kept it.
        await cloud.redis("HSET", record, "minor", str(SETUP_MINOR - 1))
        async with linked(url, await token(cloud, device)) as link:
            await link.say(resuming(answer, 0, **said))
            resumed = await link.hear()
            assert (resumed["resumed"], resumed["protocol"]) == (True, f"3.{SETUP_MINOR - 1}")
            assert "setup" not in await shown(cloud, tokens, home, device)
            problem(await asked(cloud, tokens, path, "openSetup", None), 409, "device_unsupported")
            # A change that would say set-up is open is not read at 3.15. The device's first
            # ping follows it, and the session, below both sides, ends once quiet (the cloud
            # link 3.18, A session older than both sides).
            await link.say({"type": "device.changed", "seq": 1, "setup": {"open": True}})
            await link.say({"type": "ping", "received": 0})
            assert (await link.hear())["type"] == "pong"
            assert await link.hear() == {"type": "bye", "reason": "newer_version"}
            assert "setup" not in await shown(cloud, tokens, home, device)
        # Its new session, of 3.16, reports it.
        async with linked(url, await token(cloud, device)) as link:
            await link.open(**said)
            assert (await shown(cloud, tokens, home, device))["setup"] == {"open": False}


@pytest.mark.parametrize(
    ("minor", "kept"),
    [
        pytest.param(16, (True, "beta", False, True, True), id="3.16"),
        pytest.param(15, (True, "beta", False, True, None), id="3.15"),
        pytest.param(14, (True, "beta", False, None, None), id="3.14"),
        pytest.param(7, (False, None, None, None, None), id="3.7"),
    ],
)
async def test_a_session_is_kept_with_what_it_carries_of_the_reports(
    cloud, minor: int, kept: tuple[Any, ...]
) -> None:
    """Its version, and none of the reports that a device.changed of it cannot carry: update
    before 3.8, with the owner's update choices, drop_in before 3.15 and setup before 3.16
    (the cloud link 3.18, A resuming hello; ai-platform's ADR-0035, decision 1). Never under
    another registration of the same device, which a session of its own describes, as each
    write of a session is."""
    _, _, device = await registered(cloud)
    reads = (
        "SELECT create_time, session_major, session_minor, update_report IS NOT NULL AS reported,"
        " chosen_channel, chosen_automatic, drop_in, setup_open FROM devices.devices"
        " WHERE id = :id"
    )
    reported = (
        "UPDATE devices.devices SET update_report = '{}', chosen_channel = 'beta',"
        " chosen_automatic = false, drop_in = true, setup_open = true WHERE id = :id"
    )
    await cloud.sql(reported, id=device.id)
    [[made, *_]] = await cloud.sql(reads, id=device.id)
    held = (True, "beta", False, True, True)
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        for registration, link, left in (
            (made - timedelta(seconds=1), (None, None), held),
            (made, (3, minor), kept),
        ):
            async with PostgresStore(engine).transaction() as store:
                await store.keep_session(device.id, registration, (3, minor), carried(minor))
            [row] = await cloud.sql(reads, id=device.id)
            assert tuple(row)[1:] == (*link, *left)
    finally:
        await engine.dispose()

# SPDX-License-Identifier: MIT
"""LiveKit, as the cloud reaches it (docs/decisions/0021-livekit-rooms.md): the server that a
deployment names, whole or not at all; its keys, read only then, and never shown; the tokens
that the cloud signs; and its client, against a LiveKit server on this machine (tests/rooms.py)."""

import asyncio
import base64
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from livekit import api, rtc
from livekit.protocol import models
from pydantic import ValidationError
from rooms import KEYS, Server, livekit_server

from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.livekit import (
    LIVEKIT_API_KEY_ENV,
    LIVEKIT_API_SECRET_ENV,
    LiveKit,
    LiveKitKeys,
    LiveKitSettings,
    livekit_client,
)

pytestmark = pytest.mark.anyio

NAMED = {
    "url": "wss://media.cloud.example",
    "api_url": "https://media.cloud.example",
    "token_lifetime": 600,
    "timeout": 5,
}
NONE = NAMED | {"url": "", "api_url": ""}
ENVIRON = {LIVEKIT_API_KEY_ENV: "key", LIVEKIT_API_SECRET_ENV: "hunter2"}


@pytest.mark.parametrize(
    "changes",
    [
        {"url": ""},
        {"api_url": ""},
        {"url": "https://media.cloud.example"},
        {"api_url": "wss://media.cloud.example"},
        {"url": "wss://"},
        {"api_url": "https://"},
        {"url": "wss://media.cloud.example/" + "a" * 2048},
    ],
)
def test_a_deployment_names_a_server_whole_or_none(changes: dict[str, Any]) -> None:
    assert LiveKitSettings(**NAMED).named
    assert not LiveKitSettings(**NONE).named
    with pytest.raises(ValidationError):
        LiveKitSettings(**(NAMED | changes))


@pytest.mark.parametrize(
    ("api_url", "agent_url"),
    [
        ("https://media.cloud.example", "wss://media.cloud.example"),
        ("http://127.0.0.1:7880", "ws://127.0.0.1:7880"),
    ],
)
def test_the_agents_connect_where_the_cloud_calls_the_server(api_url: str, agent_url: str) -> None:
    """Which may be nearer to the cloud than the devices' address (config/base.toml)."""
    assert LiveKitSettings(**(NAMED | {"api_url": api_url})).agent_url == agent_url


def test_the_keys_are_read_only_for_a_server_and_never_shown() -> None:
    named, none = LiveKitSettings(**NAMED), LiveKitSettings(**NONE)
    keys = LiveKitKeys.read(named, ENVIRON)
    assert keys == LiveKitKeys("key", "hunter2")
    assert "hunter2" not in repr(keys)
    assert LiveKitKeys.read(none, {}) is None
    for missing in ENVIRON:
        left = {name: value for name, value in ENVIRON.items() if name != missing}
        with pytest.raises(ConfigError, match=missing) as raised:
            LiveKitKeys.read(named, left)
        assert "hunter2" not in str(raised.value)
    with pytest.raises(ConfigError, match=LIVEKIT_API_SECRET_ENV) as raised:
        LiveKitKeys.read(named, ENVIRON | {LIVEKIT_API_SECRET_ENV: "hunter 2"})
    assert "hunter" not in str(raised.value)
    with pytest.raises(ConfigError, match=LIVEKIT_API_KEY_ENV):
        LiveKitKeys.read(named, ENVIRON | {LIVEKIT_API_KEY_ENV: "a key"})
    # The client of the server named, with its keys; none without one.
    assert livekit_client(none, None) is None
    assert isinstance(livekit_client(named, keys), LiveKit)
    with pytest.raises(ConfigError, match=LIVEKIT_API_KEY_ENV):
        livekit_client(named, None)


def claims(token: str) -> dict[str, Any]:
    """The claims of ``token``, a JWT, as they are written."""
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_a_token_lets_one_identity_into_one_room_with_its_microphone_alone() -> None:
    """And to hear the others, for token_lifetime, and nothing else (ADR-0027, decision 4)."""
    livekit = LiveKit(LiveKitSettings(**NAMED), KEYS)
    token = livekit.token("bi", "person-1")
    verified = api.TokenVerifier(KEYS.api_key, KEYS.api_secret).verify(token)
    assert verified.identity == "person-1"
    video = verified.video
    assert video is not None
    assert (video.room_join, video.room) == (True, "bi")
    assert video.can_publish_sources == ["microphone"]
    assert (video.can_publish_data, video.can_subscribe) == (False, True)
    assert not (video.room_create or video.room_list or video.room_admin or video.room_record)
    assert not (video.agent or video.hidden or video.recorder or video.can_update_own_metadata)
    written = claims(token)
    assert 600 <= written["exp"] - written["nbf"] <= 601
    # It names no one: LiveKit, LiveKit Cloud included, learns no person's name.
    assert "name" not in written
    with pytest.raises(Exception, match=r"(?i)signature"):
        api.TokenVerifier(KEYS.api_key, "another-secret-of-32-characters-or-more").verify(token)


def test_a_device_s_token_in_a_conversation_publishes_data_too() -> None:
    """What it heard before the agent came, and that it stopped an answer, which it sends the
    agent (docs/decisions/0031-conversations.md, decision 3); still no camera or screen."""
    livekit = LiveKit(LiveKitSettings(**NAMED), KEYS)
    token = livekit.token("bi", "device-1", data=True)
    video = api.TokenVerifier(KEYS.api_key, KEYS.api_secret).verify(token).video
    assert video is not None
    assert (video.room_join, video.room) == (True, "bi")
    assert video.can_publish_sources == ["microphone"]
    assert (video.can_publish_data, video.can_subscribe) == (True, True)
    assert not (video.room_create or video.room_admin or video.agent or video.hidden)


@pytest.mark.parametrize(
    ("state", "joined"),
    [
        pytest.param(api.ParticipantInfo.JOINING, False, id="joining"),
        pytest.param(api.ParticipantInfo.JOINED, False, id="joined"),
        pytest.param(api.ParticipantInfo.ACTIVE, True, id="active"),
        pytest.param(api.ParticipantInfo.DISCONNECTED, False, id="disconnected"),
    ],
)
async def test_a_device_has_joined_once_its_media_connects(
    state: int, joined: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LiveKit's ACTIVE, "ICE connectivity established" (livekit/protocol,
    livekit_models.proto, read 2026-12-24): before it, no one hears the device yet. No
    test holds a device of its own at a state before, so they come from LiveKit's answer."""
    livekit = LiveKit(LiveKitSettings(**NAMED), KEYS)

    async def get_participant(asked: api.RoomParticipantIdentity) -> api.ParticipantInfo:
        assert (asked.room, asked.identity) == ("bi", "device-1")
        return api.ParticipantInfo(identity=asked.identity, state=state)

    client = SimpleNamespace(room=SimpleNamespace(get_participant=get_participant))
    monkeypatch.setattr(livekit, "_client", lambda: client)
    assert await livekit.joined("bi", "device-1") is joined


async def test_the_agent_that_fails_is_not_replaced() -> None:
    """LiveKit Cloud sends another to the room by default, once the conversation ended."""
    asked = []

    async def make(request: web.Request) -> web.Response:
        asked.append(api.CreateRoomRequest.FromString(await request.read()))
        return web.Response(
            body=models.Room().SerializeToString(), content_type="application/protobuf"
        )

    application = web.Application()
    application.router.add_post("/twirp/livekit.RoomService/CreateRoom", make)
    async with TestServer(application) as server:
        livekit = LiveKit(
            LiveKitSettings(**(NAMED | {"api_url": str(server.make_url("")).rstrip("/")})), KEYS
        )
        try:
            await livekit.open_room("hai", agent="conversation")
        finally:
            await livekit.aclose()
    [request] = asked
    assert request.name == "hai"
    [dispatch] = request.agents
    assert dispatch.agent_name == "conversation"
    assert dispatch.restart_policy == api.JobRestartPolicy.JRP_NEVER


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Server]:
    with livekit_server(tmp_path / "livekit.log") as running:
        yield running


async def test_the_cloud_opens_a_room_sees_who_joins_it_and_closes_it(server) -> None:
    settings = LiveKitSettings(
        url=server.url, api_url=server.api_url, token_lifetime=600, timeout=5
    )
    livekit = LiveKit(settings, KEYS)
    try:
        assert await livekit.open_rooms([]) == set()
        assert not await livekit.joined("bi", "device-1")
        # A room made for an agent has LiveKit dispatch it there; one made without, only the
        # agents registered without a name, which the cloud's is not (ADR-0031).
        await livekit.open_room("with-agent", agent="conversation")
        server_api = api.LiveKitAPI(server.api_url, KEYS.api_key, KEYS.api_secret)
        try:
            dispatched = await server_api.agent_dispatch.list_dispatch("with-agent")
            assert [each.agent_name for each in dispatched] == ["conversation"]
            await livekit.open_room("without")
            unnamed = await server_api.agent_dispatch.list_dispatch("without")
            assert [each.agent_name for each in unnamed] == [""]
            for room in ("with-agent", "without"):
                await livekit.close_room(room)
        finally:
            await server_api.aclose()
        # A token opens no room that the cloud did not make.
        early = rtc.Room()
        with pytest.raises(rtc.ConnectError):
            await early.connect(server.url, livekit.token("bi", "device-1"))
        await livekit.open_room("bi")
        assert await livekit.open_rooms(["bi", "elsewhere"]) == {"bi"}
        assert not await livekit.joined("bi", "device-1")
        device = rtc.Room()
        await device.connect(server.url, livekit.token("bi", "device-1"))
        try:
            async with asyncio.timeout(10):
                while not await livekit.joined("bi", "device-1"):
                    await asyncio.sleep(0.05)
            assert not await livekit.joined("bi", "person-1")
            # Closing it disconnects everyone in it.
            await livekit.close_room("bi")
            async with asyncio.timeout(10):
                while device.isconnected():
                    await asyncio.sleep(0.05)
        finally:
            await device.disconnect()
        assert await livekit.open_rooms(["bi"]) == set()
        # One already closed is closed.
        await livekit.close_room("bi")
        assert not await livekit.joined("bi", "device-1")
    finally:
        await livekit.aclose()

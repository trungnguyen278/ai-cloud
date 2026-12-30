# SPDX-License-Identifier: MIT
"""LiveKit, which carries the conversations' audio (docs/decisions/0003-conversation-pipeline.md,
docs/decisions/0004-hosting.md, docs/decisions/0021-livekit-rooms.md): where its server
is, its keys, and the cloud's client of its server API, which makes and closes rooms, learns
who joined them, and signs each participant's token. A deployment may name no server: it then
reads no keys, and carries no conversation.

The client is LiveKit's own SDK, ``livekit-api``, as LiveKit's agents use it. Its URL and keys
are always given to it: without them it would read ``LIVEKIT_URL``, ``LIVEKIT_API_KEY`` and
``LIVEKIT_API_SECRET`` from the environment. A token is a secret: it is never logged, and the
cloud keeps none (the cloud link's SEC-5; the app API, Security and privacy).
"""

import datetime
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Self
from urllib.parse import urlsplit

import aiohttp
from livekit import api
from pydantic import AfterValidator, Field, model_validator

from ai_cloud.shared.config import ConfigError, Settings
from ai_cloud.shared.hostnames import hostname
from ai_cloud.shared.secrets import read_secret

LIVEKIT_API_KEY_ENV = "AI_CLOUD_LIVEKIT_API_KEY"
LIVEKIT_API_SECRET_ENV = "AI_CLOUD_LIVEKIT_API_SECRET"
# The track source that a participant may publish: its microphone (the cloud link, The room).
MICROPHONE = "microphone"
# The longest address that the protocols carry ($defs/conversation_start, media; the app API's
# $defs/drop_in, media).
_URL_MAX = 2048


def _host(value: str) -> str:
    """``value``, if it is empty or names a host."""
    if value and hostname(urlsplit(value).netloc) is None:
        raise ValueError("the address names no host")
    return value


class LiveKitSettings(Settings):
    # The server, as devices and apps reach it: wss://, or ws:// to this machine, for
    # development (the cloud link's SEC-1). Empty when the deployment names none.
    url: Annotated[
        str, Field(pattern=r"^(wss?://.*)?$", max_length=_URL_MAX), AfterValidator(_host)
    ]
    # Its server API, as the cloud reaches it; empty with url.
    api_url: Annotated[
        str, Field(pattern=r"^(https?://.*)?$", max_length=_URL_MAX), AfterValidator(_host)
    ]
    # Seconds a participant's token lets it join its room.
    token_lifetime: Annotated[int, Field(ge=1)]
    # Seconds a call of the server API may take.
    timeout: Annotated[float, Field(gt=0)]

    @model_validator(mode="after")
    def _both_or_neither(self) -> Self:
        # A server that the cloud reaches, and that no one else can, or the reverse, would
        # carry nothing.
        if bool(self.url) != bool(self.api_url):
            raise ValueError("url and api_url are both given, or neither")
        return self

    @property
    def named(self) -> bool:
        """Whether the deployment names a server."""
        return bool(self.url)

    @property
    def agent_url(self) -> str:
        """The server as the cloud's agents connect to it: ``api_url``, by WebSocket."""
        return "ws" + self.api_url.removeprefix("http")


@dataclass(frozen=True)
class LiveKitKeys:
    """The key and secret that sign the cloud's calls of the server API and its tokens."""

    api_key: str
    api_secret: str = field(repr=False)

    @classmethod
    def read(
        cls, settings: LiveKitSettings, environ: Mapping[str, str] | None = None
    ) -> Self | None:
        """The keys of the server that ``settings`` name, from the environment or the secret
        store; ``None`` when they name none, since a process reads the secrets that it needs,
        and no more. ``ConfigError`` names what is missing, never a value."""
        if not settings.named:
            return None
        key = read_secret(LIVEKIT_API_KEY_ENV, environ)
        secret = read_secret(LIVEKIT_API_SECRET_ENV, environ)
        if any(character.isspace() for character in key + secret):
            raise ConfigError(
                f"{LIVEKIT_API_KEY_ENV} and {LIVEKIT_API_SECRET_ENV} hold no white space"
            )
        return cls(key, secret)


class LiveKit:
    """The cloud's client of one LiveKit server. Its connections open as it is first used,
    and close with ``aclose``."""

    def __init__(self, settings: LiveKitSettings, keys: LiveKitKeys) -> None:
        self.url = settings.url
        self._settings = settings
        self._keys = keys
        self._api: api.LiveKitAPI | None = None

    def token(self, room: str, identity: str, *, data: bool = False) -> str:
        """A token that lets ``identity`` join ``room`` alone, for ``token_lifetime``: to
        publish its microphone, and no camera, screen or data, and to subscribe (ai-platform's
        ADR-0027, decision 4). With ``data``, it may publish data too: a device's, in a
        conversation with the agent, sends it what it heard before the agent came, and its
        messages in the room (the cloud link, The room; docs/decisions/0031-conversations.md,
        decision 3). It names no one, since the cloud link names the person in its own
        message, and the server needs no name (docs/decisions/0021-livekit-rooms.md, decision
        4). It makes no room: only the cloud does."""
        grants = api.VideoGrants(
            room_join=True,
            room=room,
            can_publish=True,
            can_publish_sources=[MICROPHONE],
            can_publish_data=data,
            can_subscribe=True,
        )
        token = (
            api.AccessToken(self._keys.api_key, self._keys.api_secret)
            .with_identity(identity)
            .with_ttl(datetime.timedelta(seconds=self._settings.token_lifetime))
            .with_grants(grants)
        )
        return token.to_jwt()

    async def open_room(self, room: str, *, agent: str | None = None) -> None:
        """Make ``room``; with ``agent``, the agent that registered under that name joins it,
        which LiveKit dispatches to it as it makes the room: "a RoomAgentDispatch object can be
        passed to automatically dispatch a named agent to a room" (docs.livekit.io, RoomService
        APIs, read 2026-12-27; docs/decisions/0031-conversations.md, decision 2). It is not sent
        there again if it fails, as LiveKit Cloud does by default: the conversation that it held
        ended with it. Without, no agent joins it."""
        agents = (
            []
            if agent is None
            else [
                api.RoomAgentDispatch(
                    agent_name=agent, restart_policy=api.JobRestartPolicy.JRP_NEVER
                )
            ]
        )
        await self._client().room.create_room(api.CreateRoomRequest(name=room, agents=agents))

    async def close_room(self, room: str) -> None:
        """Close ``room``, which disconnects everyone in it; one already closed is closed."""
        try:
            await self._client().room.delete_room(api.DeleteRoomRequest(room=room))
        except api.ServerError as error:
            if error.code != api.ServerErrorCode.NOT_FOUND:
                raise

    async def joined(self, room: str, identity: str) -> bool:
        """Whether ``identity`` is in ``room``, its media connected: what LiveKit calls
        active, and its webhooks' ``participant_joined``."""
        try:
            participant = await self._client().room.get_participant(
                api.RoomParticipantIdentity(room=room, identity=identity)
            )
        except api.ServerError as error:
            if error.code == api.ServerErrorCode.NOT_FOUND:
                return False
            raise
        return participant.state == api.ParticipantInfo.ACTIVE

    async def open_rooms(self, rooms: Collection[str]) -> set[str]:
        """Those of ``rooms`` that are open: LiveKit closes one that everyone left, once its
        ``departure_timeout`` passes, 20 seconds unless the room says otherwise
        (docs.livekit.io, RoomService APIs, CreateRoom, read 2026-12-23)."""
        if not rooms:
            return set()
        found = await self._client().room.list_rooms(api.ListRoomsRequest(names=list(rooms)))
        return {room.name for room in found.rooms}

    async def aclose(self) -> None:
        if self._api is not None:
            await self._api.aclose()
            self._api = None

    def _client(self) -> api.LiveKitAPI:
        # Made in a coroutine, as aiohttp asks of a session.
        if self._api is None:
            self._api = api.LiveKitAPI(
                self._settings.api_url,
                self._keys.api_key,
                self._keys.api_secret,
                timeout=aiohttp.ClientTimeout(total=self._settings.timeout),
            )
        return self._api


def livekit_client(settings: LiveKitSettings, keys: LiveKitKeys | None) -> LiveKit | None:
    """The cloud's client of the server that ``settings`` name, with its ``keys``, as
    ``LiveKitKeys.read`` gives them; ``None`` when they name none."""
    if not settings.named:
        return None
    if keys is None:
        raise ConfigError(f"{LIVEKIT_API_KEY_ENV} and {LIVEKIT_API_SECRET_ENV} are needed")
    return LiveKit(settings, keys)

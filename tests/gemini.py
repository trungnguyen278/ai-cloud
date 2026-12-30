# SPDX-License-Identifier: MIT
"""A Live API of the tests' own: its WebSocket, its setup and its messages, as Google's API
reference gives them (Live API, read 2026-12-30), for Gemini Live and Gemini Transcribe Live. Each
test says what the model does, in whichever order. It speaks TLS alone, as Google's SDK does."""

import asyncio
import base64
import contextlib
import json
import re
import ssl
from collections.abc import AsyncIterator
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any

from tls import LOOPBACK, authority
from websockets.asyncio.server import Request, Response, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
# The seconds that a test waits for what is to come at once.
SOON = 5
# What Google closes a connection with, for a message that breaks its reference (RFC 6455, 7.4.1).
_INVALID = 1007
# In place of a session (LiveApi.refusals): a connection that is taken, and answered nothing.
HANGS = 0
# What Google says as it refuses, which nobody is to read in a log.
WORDS = "the server's own words"


class Session:
    """One session, as the model has it."""

    def __init__(self, socket: ServerConnection, setup: dict[str, Any]) -> None:
        self._socket = socket
        self.setup = setup
        # The sound that it was given; and what else it was sent, in its order.
        self.sound = b""
        self._messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._more = asyncio.Event()
        self.closed = asyncio.Event()

    @property
    def key(self) -> str | None:
        """The key that opened it."""
        assert self._socket.request is not None
        return self._socket.request.headers.get("x-goog-api-key")

    async def say(self, *messages: dict[str, Any]) -> None:
        """Send ``messages``, each as the reference's ``BidiGenerateContentServerMessage``."""
        for message in messages:
            await self._socket.send(json.dumps(message).encode())

    async def told(self) -> dict[str, Any]:
        """The next message that is no sound."""
        async with asyncio.timeout(SOON):
            return await self._messages.get()

    @property
    def told_nothing(self) -> bool:
        return self._messages.empty()

    async def heard(self, sound: bytes) -> None:
        """Wait until it was given ``sound``, and no other."""
        async with asyncio.timeout(SOON):
            while len(self.sound) < len(sound):
                self._more.clear()
                await self._more.wait()
        assert self.sound == sound

    async def close(self, code: int = 1011, reason: str = "") -> None:
        await self._socket.close(code, reason)

    def break_off(self) -> None:
        """End the connection with no word of it, as a network that is lost."""
        self._socket.transport.abort()

    def deafen(self) -> None:
        """Read nothing more, and so answer no close."""
        self._socket.transport.pause_reading()  # type: ignore[attr-defined]

    async def _read(self) -> None:
        automatic = not self._detection.get("disabled", False)
        history = self.setup.get("historyConfig", {}).get("initialHistoryInClientContent", False)
        async for raw in self._socket:
            message = _camel(json.loads(raw))
            spoken = message.get("realtimeInput", {})
            if history:
                # "The server will wait and at first process client_content messages".
                history = not message["clientContent"].get("turnComplete", False)
            if automatic and ("activityStart" in spoken or "activityEnd" in spoken):
                await self._socket.close(_INVALID, "Explicit activity control is not supported")
                return
            if "audio" in spoken:
                assert spoken["audio"]["mimeType"] == "audio/pcm;rate=16000"
                self.sound += _bytes(spoken["audio"]["data"])
                self._more.set()
            else:
                self._messages.put_nowait(message)

    @property
    def _detection(self) -> dict[str, Any]:
        found: dict[str, Any] = self.setup.get("realtimeInputConfig", {}).get(
            "automaticActivityDetection", {}
        )
        return found


def _bytes(text: str) -> bytes:
    """A protocol buffer's bytes: base64 of either alphabet (ProtoJSON), of which Google's SDK
    writes the URL-safe one."""
    return base64.b64decode(text.replace("-", "+").replace("_", "/"), validate=True)


def _camel(message: Any) -> Any:
    """``message`` with the reference's names, for which a client may write a protocol buffer's own,
    ``realtime_input`` for ``realtimeInput`` (ProtoJSON, Field names), as Google's SDK does here
    and there."""
    if isinstance(message, list):
        return [_camel(each) for each in message]
    if not isinstance(message, dict):
        return message
    return {
        re.sub("_([a-z])", lambda found: found[1].upper(), name): _camel(value)
        for name, value in message.items()
    }


@dataclass(frozen=True)
class Brief:
    """A session that opens, and is closed before it hears anything."""

    code: int
    reason: str


class LiveApi:
    """The API at ``url``: each session that opened waits in its model's line."""

    def __init__(self) -> None:
        self.url = ""
        self._opened: dict[str, asyncio.Queue[Session]] = {}
        # What each connection to come gets in place of a session: a status of HTTP, or a code
        # that closes it once it said what it asks for, with its reason or WORDS, or HANGS. None
        # for a session, and Brief for one that closes as it opens.
        self.refusals: list[int | tuple[int, str] | Brief | None] = []
        # When each connection came, by the loop's clock.
        self.connected: list[float] = []

    @property
    def connections(self) -> int:
        return len(self.connected)

    async def session(self, model: str = "gemini-4-live") -> Session:
        """The next session with ``model``."""
        async with asyncio.timeout(SOON):
            return await self._line(model).get()

    def _line(self, model: str) -> asyncio.Queue[Session]:
        return self._opened.setdefault(f"models/{model}", asyncio.Queue())

    def _asked(self, connection: ServerConnection, request: Request) -> Response | None:
        self.connected.append(asyncio.get_running_loop().time())
        if request.path != _PATH:
            return connection.respond(HTTPStatus.NOT_FOUND, "")
        match self.refusals[:1]:
            case [int(status)] if HANGS < status < 1000:
                self.refusals.pop(0)
                return connection.respond(HTTPStatus(status), WORDS)
        return None

    async def _serve(self, socket: ServerConnection) -> None:
        with contextlib.suppress(ConnectionClosed):
            setup = _camel(json.loads(await socket.recv()))["setup"]
            match self.refusals.pop(0) if self.refusals else None:
                case None:
                    pass
                case Brief(code, reason):
                    # Both at once, so that nothing is heard between the two.
                    await socket.send(json.dumps({"setupComplete": {}}).encode())
                    return await socket.close(code, reason)
                case 0:
                    return await socket.wait_closed()
                case (code, reason):
                    return await socket.close(code, reason)
                case code:
                    return await socket.close(code, WORDS)
            await socket.send(json.dumps({"setupComplete": {}}).encode())
            session = Session(socket, setup)
            self._opened.setdefault(setup["model"], asyncio.Queue()).put_nowait(session)
            try:
                await session._read()
            finally:
                session.closed.set()


@contextlib.asynccontextmanager
async def live_api(directory: Path) -> AsyncIterator[tuple[LiveApi, Path]]:
    """The API, and the file of the authority that its certificate comes from, in
    ``directory``."""
    certificate, key = authority(directory, "gemini")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    api = LiveApi()
    async with serve(
        api._serve, LOOPBACK, 0, ssl=context, process_request=api._asked, close_timeout=1
    ) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        api.url = f"https://{LOOPBACK}:{port}"
        yield api, certificate


# The messages that a model sends.


def content(**fields: Any) -> dict[str, Any]:
    return {"serverContent": fields}


def activity(kind: str) -> dict[str, Any]:
    """The model found where a speech starts, ``START``, or ends, ``END``."""
    return {"voiceActivity": {"type": f"ACTIVITY_{kind}", "audioOffset": "1.5s"}}


def wrote(text: str, **fields: Any) -> dict[str, Any]:
    """The model wrote down what the person said."""
    return content(inputTranscription={"text": text, **fields})


def voice(pcm: bytes) -> dict[str, Any]:
    blob = {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(pcm).decode()}
    return content(modelTurn={"role": "model", "parts": [{"inlineData": blob}]})


def said(text: str) -> dict[str, Any]:
    """The text of what the model says."""
    return content(outputTranscription={"text": text})


def ended(status: str | None = "IDLE", **fields: Any) -> dict[str, Any]:
    """The model ended its turn, and what it says beside."""
    if status is not None:
        fields["interactionStatus"] = status
    return content(turnComplete=True, **fields)


def waits() -> dict[str, Any]:
    """The model waits for the person to go on. The reference does not say whether the end of its
    turn comes with it, before it or after it; Google's SDK has one message that says both, and a
    reason, in its own test (google-genai 3.12.0, tests/live/test_live_response.py)."""
    return content(waitingForInput=True)


def ended_waiting() -> dict[str, Any]:
    """Both in one, as the SDK's test has them."""
    return ended(None, turnCompleteReason="NEED_MORE_INPUT", waitingForInput=True)


def used(message: dict[str, Any] | None = None, **counts: Any) -> dict[str, Any]:
    """``message``, and beside it what its turn took so far: ``usageMetadata``, by its names, those
    by modality as ``promptTokensDetails={"AUDIO": 25}``."""
    usage = {
        name: [{"modality": each, "tokenCount": tokens} for each, tokens in count.items()]
        if isinstance(count, dict)
        else count
        for name, count in counts.items()
    }
    return {**(message or {}), "usageMetadata": usage}


def called(name: str, call: str = "call-1") -> dict[str, Any]:
    return {"toolCall": {"functionCalls": [{"id": call, "name": name, "args": {}}]}}


def resumes(handle: str) -> dict[str, Any]:
    """The session can be resumed by ``handle``, "empty if resumable=false"."""
    return {"sessionResumptionUpdate": {"newHandle": handle, "resumable": bool(handle)}}


def leaves(seconds: float) -> dict[str, Any]:
    return {"goAway": {"timeLeft": f"{seconds}s"}}

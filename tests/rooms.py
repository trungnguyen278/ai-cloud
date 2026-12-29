# SPDX-License-Identifier: MIT
"""LiveKit for the tests (docs/decisions/0021-livekit-rooms.md): the keys that the tests' clouds
sign with, rooms kept in memory for the tests of what the cloud does around them, and a LiveKit
server on this machine for the tests of the cloud's client of one.

The server is the program that ``LIVEKIT_SERVER`` names, or ``livekit-server`` on the PATH, as
ai-robot's tests run it: CI downloads it (.github/actions/livekit-server). Without it, its tests are
skipped on a developer's machine, and fail in CI, which sets ``CI``.
"""

import asyncio
import contextlib
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from ai_cloud.shared.livekit import LiveKitKeys

# The keys of the tests' clouds, and of their LiveKit server. LiveKit wants a secret of 32
# characters at least.
KEY = "tests"
SECRET = "a-secret-of-the-tests-that-is-long-enough"
KEYS = LiveKitKeys(KEY, SECRET)
# The address that the rooms kept in memory give, as a deployment's would be.
URL = "wss://media.cloud.example"
# Seconds the server may take to listen, and how many times it is started for it to.
STARTING = 20.0
STARTS = 5


@dataclass
class Rooms:
    """Rooms kept in memory, which the tests say who joined: the drop_ins and conversation
    modules' ``Rooms`` port. Each token names its room and its identity, and holds no
    secret."""

    url: str = URL
    # Each token made, as (room, identity), and those that publish data too.
    tokens: list[tuple[str, str]] = field(default_factory=list)
    data: list[tuple[str, str]] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)
    # The agent dispatched to each room that one joins.
    agents: dict[str, str] = field(default_factory=dict)
    closed: list[str] = field(default_factory=list)
    # Who is in each room, media connected.
    present: set[tuple[str, str]] = field(default_factory=set)
    # Whether LiveKit cannot be reached, as each call then fails.
    down: bool = False
    # Whether LiveKit answers no call to open a room, which then waits for ever.
    silent: bool = False

    def token(self, room: str, identity: str, *, data: bool = False) -> str:
        self.tokens.append((room, identity))
        if data:
            self.data.append((room, identity))
        return f"{room}.{identity}"

    async def open_room(self, room: str, *, agent: str | None = None) -> None:
        if self.down:
            raise ConnectionError("LiveKit cannot be reached")
        if self.silent:
            await asyncio.Event().wait()
        self.opened.append(room)
        if agent is not None:
            self.agents[room] = agent

    async def close_room(self, room: str) -> None:
        self.closed.append(room)
        self.present = {each for each in self.present if each[0] != room}

    async def joined(self, room: str, identity: str) -> bool:
        return (room, identity) in self.present

    async def open_rooms(self, rooms: Collection[str]) -> set[str]:
        return {room for room in rooms if room in self.opened and room not in self.closed}

    async def aclose(self) -> None:
        pass


@dataclass(frozen=True)
class Server:
    """A LiveKit server on this machine: its address as participants reach it, and its server
    API's."""

    url: str
    api_url: str


def _free_port(kind: socket.SocketKind = socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as probe:
        # On every address of the machine, where the server takes the media: a port free on
        # this one alone may be a connection's on another.
        probe.bind(("", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def livekit_server(log: Path) -> Iterator[Server]:
    """A LiveKit server for the block's length, with the tests' keys, listening on this machine
    only, its output in ``log``."""
    program = os.environ.get("LIVEKIT_SERVER") or shutil.which("livekit-server")
    if not program:
        message = "no LiveKit server: set LIVEKIT_SERVER, or put livekit-server on the PATH"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    process, port = _started(program, log)
    try:
        yield Server(f"ws://127.0.0.1:{port}", f"http://127.0.0.1:{port}")
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _started(program: str, log: Path) -> tuple[subprocess.Popen[bytes], int]:
    """A LiveKit server that answers, and its port: on others, up to ``STARTS`` times, when it
    ends as it starts, since something may take one of its ports before it does."""
    for _ in range(STARTS):
        port = _free_port()
        process = _start(program, port, log)
        deadline = time.monotonic() + STARTING
        while process.poll() is None:
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return process, port
            if time.monotonic() > deadline:
                process.kill()
                process.wait()
                raise RuntimeError(f"{program} did not answer:\n{_said(log)}")
            time.sleep(0.1)
    raise RuntimeError(f"{program} did not start:\n{_said(log)}")


def _said(log: Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace")[-2000:]


def _start(program: str, port: int, log: Path) -> subprocess.Popen[bytes]:
    # Only the cloud makes rooms, as a deployment's server is set (docs/decisions/0021): a
    # token lets no one make one (LiveKit's config-sample.yaml, room.auto_create, v1.14.1).
    config = (
        f"port: {port}\n"
        "rtc:\n"
        f"  udp_port: {_free_port(socket.SOCK_DGRAM)}\n"
        f"  tcp_port: {_free_port()}\n"
        "  use_external_ip: false\n"
        "room:\n"
        "  auto_create: false\n"
    )
    command = [
        program,
        "--bind",
        "127.0.0.1",
        "--keys",
        f"{KEY}: {SECRET}",
        "--config-body",
        config,
    ]
    with log.open("wb") as output:
        return subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT)

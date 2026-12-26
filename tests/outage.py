# SPDX-License-Identifier: MIT
"""Redis or PostgreSQL gone, as the api's own clients meet it: nothing patched in the cloud, but
its clients connecting where nothing listens, as while the store is down (docs/decisions/0027-
rates-without-redis.md, docs/decisions/0029-a-database-that-cannot-serve.md). A test that
patches a step instead lets every read of the store before it work."""

import socket
from itertools import chain
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.entry import api
from ai_cloud.shared.database import DatabaseSettings, create_engine

LOOPBACK = "127.0.0.1"
# A user that no Redis of the tests knows, and its password.
UNKNOWN_USER = "ai-cloud-unknown"
# How long ``ended`` waits for each connection's process to end, in milliseconds.
END_WAIT = 5000


class Outage:
    """The Redis clients that the api makes from now on: ``cut`` points them at a port where
    nothing listens, their connections open now included, and ``mend`` points them back."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._clients: list[Redis] = []
        self._addresses: list[tuple[str, int]] = []
        made = api.create_redis

        def making(*args: Any) -> Redis:
            client = made(*args)
            self._clients.append(client)
            return client

        monkeypatch.setattr(api, "create_redis", making)

    async def cut(self) -> None:
        port = unused_port()
        self._addresses = [_address(client) for client in self._clients]
        for client in self._clients:
            await _point(client, LOOPBACK, port)

    async def mend(self) -> None:
        for client, (host, port) in zip(self._clients, self._addresses, strict=True):
            await _point(client, host, port)

    async def misconfigure(self) -> None:
        """Not an outage, but the deployment's error that one is told from: the clients sign
        in as a user that Redis does not know, which it refuses with WRONGPASS, as when the
        URL names the wrong one, their connections open now included (Redis's AUTH docs;
        docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
        for client in self._clients:
            pool = client.connection_pool
            pool.connection_kwargs.update(username=UNKNOWN_USER, password=UNKNOWN_USER)
            for connection in chain(pool._available_connections, pool._in_use_connections):
                connection.username = connection.password = UNKNOWN_USER  # type: ignore[attr-defined]
            await pool.disconnect()


def _address(client: Redis) -> tuple[str, int]:
    kwargs = client.connection_pool.connection_kwargs
    return kwargs["host"], kwargs["port"]


async def _point(client: Redis, host: str, port: int) -> None:
    """Make ``client`` connect at ``host`` and ``port``: each connection that its pool makes,
    and each that it holds, which closes, to connect there when next used."""
    pool = client.connection_pool
    pool.connection_kwargs.update(host=host, port=port)
    for connection in chain(pool._available_connections, pool._in_use_connections):
        connection.host, connection.port = host, port  # type: ignore[attr-defined]
    await pool.disconnect()


class DatabaseOutage:
    """PostgreSQL gone, as the engines that it watches meet it: ``cut`` has each connect at a
    port where nothing listens, and ``mend`` has them connect where they did. What they hold
    open stays open, as when PostgreSQL's host goes away; ``ended`` ends it, as PostgreSQL's
    stop does."""

    def __init__(self) -> None:
        self._port: int | None = None

    def watch(self, engine: AsyncEngine) -> AsyncEngine:
        event.listen(engine.sync_engine, "do_connect", self._connecting)
        return engine

    def watch_api(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Watch the engines that the api makes from now on."""
        made = api.create_engine

        def making(*args: Any) -> AsyncEngine:
            return self.watch(made(*args))

        monkeypatch.setattr(api, "create_engine", making)

    def cut(self) -> None:
        self._port = unused_port()

    def mend(self) -> None:
        self._port = None

    def _connecting(self, _dialect: Any, _record: Any, _args: Any, params: dict[str, Any]) -> None:
        if self._port is not None:
            params.update(host=LOOPBACK, port=self._port)


async def ended(url: str, settings: DatabaseSettings, name: str = api.APPLICATION_NAME) -> None:
    """End the connections to the database at ``url`` that are named ``name``, the api's if
    none, as PostgreSQL's stop or restart does, once each one's process has ended
    (pg_terminate_backend, PostgreSQL 18, 9.28.2)."""
    engine = create_engine(url, settings, "ai-cloud outage")
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid, :wait) FROM pg_stat_activity"
                    " WHERE application_name = :name"
                ),
                {"wait": END_WAIT, "name": name},
            )
    finally:
        await engine.dispose()


def unused_port() -> int:
    """A port of this machine where nothing listens."""
    with socket.socket() as unused:
        unused.bind((LOOPBACK, 0))
        return unused.getsockname()[1]

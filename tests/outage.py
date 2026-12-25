# SPDX-License-Identifier: MIT
"""Redis gone, as the api's own clients meet it: nothing patched in the cloud, but its clients
connecting where nothing listens, as while Redis is down (docs/decisions/0027-rates-without-
redis.md). A test that patches a step instead lets every read of Redis before it work."""

import socket
from itertools import chain
from typing import Any

import pytest
from redis.asyncio import Redis

from ai_cloud.entry import api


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
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        self._addresses = [_address(client) for client in self._clients]
        for client in self._clients:
            await _point(client, "127.0.0.1", port)

    async def mend(self) -> None:
        for client, (host, port) in zip(self._clients, self._addresses, strict=True):
            await _point(client, host, port)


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

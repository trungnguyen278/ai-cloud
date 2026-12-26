# SPDX-License-Identifier: MIT
"""What the API answers of a store, in one place for every route: 503 with no Retry-After for
one that cannot serve now, as OAuth's temporarily_unavailable at an OAuth endpoint; and for one
set up wrong, which waiting does not mend, the error itself, which the server answers 500 and
logs (shared.problems; docs/decisions/0029-a-database-that-cannot-serve.md,
docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""

import ssl
from collections.abc import Callable

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis import exceptions

from ai_cloud.shared import oauth, problems
from ai_cloud.shared.database import DatabaseUnreachable
from ai_cloud.shared.rates import RatesUnavailable

ROUTE = "/route"
ENDPOINT = "/token"


def certificate_refused() -> exceptions.ConnectionError:
    """What redis-py raises for a certificate of Redis's that does not verify: a
    ConnectionError from ssl's error (redis/asyncio/connection.py, AbstractConnection.connect)."""
    error = exceptions.ConnectionError("Error connecting to localhost:6380.")
    error.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
    return error


# What a store raises while it cannot serve now.
OUTAGES: dict[str, Callable[[], Exception]] = {
    "refused": lambda: exceptions.ConnectionError("Connection refused"),
    "timeout": lambda: exceptions.TimeoutError("Timeout reading from socket"),
    "loading": lambda: exceptions.BusyLoadingError("Redis is loading the dataset in memory"),
    "read-only": lambda: exceptions.ReadOnlyError("You can't write against a read only replica."),
    "master down": lambda: exceptions.MasterDownError("Link with MASTER is down"),
    "memory": lambda: exceptions.OutOfMemoryError("command not allowed when used memory"),
    "rates": lambda: RatesUnavailable("the rates cannot be counted now"),
    "postgresql": lambda: DatabaseUnreachable("no connection to PostgreSQL can be had now"),
}
# What a store set up wrong raises, of the classes of an outage.
MISCONFIGURED: dict[str, Callable[[], Exception]] = {
    "password": lambda: exceptions.AuthenticationError("invalid username-password pair"),
    "authorization": lambda: exceptions.AuthorizationError("Authorization error."),
    "certificate": certificate_refused,
}


def client(error: Exception, *, raise_server_exceptions: bool = False) -> TestClient:
    """An API whose route and OAuth endpoint each raise ``error``."""
    app = FastAPI()
    problems.install(app)

    @app.get(ROUTE)
    async def route() -> None:
        raise error

    @app.post(ENDPOINT)
    @oauth.endpoint
    async def endpoint() -> None:
        raise error

    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


@pytest.mark.parametrize("make", list(OUTAGES.values()), ids=list(OUTAGES))
def test_a_store_that_cannot_serve_now_answers_503(make: Callable[[], Exception]) -> None:
    error = make()
    api = client(error)
    answer = api.get(ROUTE)
    assert answer.status_code == 503
    assert answer.headers["content-type"] == problems.MEDIA_TYPE
    assert answer.json()["type"] == "about:blank"
    assert "retry-after" not in answer.headers
    answer = api.post(ENDPOINT)
    assert answer.status_code == 503
    assert answer.json()["error"] == "temporarily_unavailable"
    assert "retry-after" not in answer.headers
    assert problems.cannot_serve(error)


@pytest.mark.parametrize("make", list(MISCONFIGURED.values()), ids=list(MISCONFIGURED))
def test_a_store_set_up_wrong_fails_as_the_cloud_s_own_error(
    make: Callable[[], Exception],
) -> None:
    """500, as any failure of the cloud's own, which the server logs: the error goes on to it."""
    error = make()
    api = client(error)
    for answer in (api.get(ROUTE), api.post(ENDPOINT)):
        assert answer.status_code == 500
        assert answer.headers["content-type"] == problems.MEDIA_TYPE
    for path, send in ((ROUTE, "get"), (ENDPOINT, "post")):
        with pytest.raises(type(error)) as raised:
            getattr(client(error, raise_server_exceptions=True), send)(path)
        assert raised.value is error
    assert not problems.cannot_serve(error)

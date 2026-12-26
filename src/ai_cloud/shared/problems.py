# SPDX-License-Identifier: MIT
"""Problem Details (RFC 9457): how the HTTP API answers an error.

A problem that a client acts on has a ``type`` of its own, which its protocol defines;
any other is ``about:blank``, and its status says it all. ``detail`` is for logs, in
English: what people read comes from the clients' own catalogs.
"""

from collections.abc import Mapping
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException
from starlette.requests import HTTPConnection

from ai_cloud.shared import database, oauth, redis
from ai_cloud.shared.rates import RatesUnavailable

MEDIA_TYPE = "application/problem+json"

# What the cloud cannot serve a request without, now: its rates' count, Redis, or PostgreSQL
# (docs/decisions/0027-rates-without-redis.md, docs/decisions/0029-a-database-that-cannot-serve.md);
# of Redis's errors, those that cannot_serve says are an outage.
UNAVAILABLE: tuple[type[Exception], ...] = (
    RatesUnavailable,
    *redis.UNREACHABLE,
    *database.UNREACHABLE,
)
# What a store that cannot be reached answers, which names neither the store nor any value
# (SEC-5).
UNREACHABLE_DETAIL = "a store that the request needs cannot be reached now"


def cannot_serve(error: BaseException) -> bool:
    """Whether ``error`` says that a store cannot serve now, which the cloud answers 503: one of
    ``UNAVAILABLE``, but none of Redis's errors that are the deployment's, such as its
    credentials refused, which answer 500 as any failure of the cloud's own does, and which the
    server logs (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    if isinstance(error, RedisError):
        return redis.unreachable(error)
    return isinstance(error, UNAVAILABLE)


class Problem(Exception):
    """An error the API answers as a problem."""

    def __init__(
        self,
        status: int,
        detail: str | None = None,
        *,
        type: str = "about:blank",
        title: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(detail or HTTPStatus(status).phrase)
        self.status = status
        self.detail = detail
        self.type = type
        # A problem of its own type has a title of its own; about:blank's is the
        # status's phrase (RFC 9457, 4.2.1).
        self.title = title or HTTPStatus(status).phrase
        self.headers = dict(headers or {})

    def body(self) -> dict[str, object]:
        """The problem as JSON: its type, title and status, and its detail if it has one."""
        body: dict[str, object] = {"type": self.type, "title": self.title, "status": self.status}
        if self.detail:
            body["detail"] = self.detail
        return body

    def response(self) -> JSONResponse:
        return JSONResponse(self.body(), self.status, headers=self.headers, media_type=MEDIA_TYPE)


def install(app: FastAPI) -> None:
    """Make ``app`` answer every error as a problem, its own and FastAPI's alike."""

    async def problem(_: Request, error: Exception) -> Response:
        assert isinstance(error, Problem)
        return error.response()

    async def http_error(_: Request, error: Exception) -> Response:
        assert isinstance(error, HTTPException)
        status = error.status_code
        # Starlette's details are its status phrases, or ours: nothing a client sent.
        detail = error.detail if error.detail != HTTPStatus(status).phrase else None
        return Problem(status, detail, headers=error.headers).response()

    async def invalid(_: Request, _error: Exception) -> Response:
        # The routes read their own bodies; this is a path or query FastAPI checked.
        return Problem(400, "the request's parameters are malformed").response()

    async def unavailable(connection: HTTPConnection, error: Exception) -> Response:
        # A rate that cannot count, Redis away, or PostgreSQL that cannot serve: 503 with no
        # Retry-After, since nobody knows how long that lasts, whatever the request met first,
        # such as the presence that it reads before its rate. An OAuth endpoint answers it as
        # OAuth does, temporarily_unavailable, and a WebSocket that is not open yet gets it as
        # its handshake's answer. Not logged here, since every request would log it: the
        # rates, the api's listeners on Redis and the engines' pools warn of it once while it
        # lasts (docs/decisions/0027-rates-without-redis.md,
        # docs/decisions/0029-a-database-that-cannot-serve.md). One of Redis's errors that is
        # no outage goes on to failed, as the error that it is
        # (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md).
        if not cannot_serve(error):
            raise error
        detail = str(error) if isinstance(error, RatesUnavailable) else UNREACHABLE_DETAIL
        if oauth.is_endpoint(connection.scope):
            return oauth.OAuthError("temporarily_unavailable", detail, 503).response()
        return Problem(503, detail).response()

    async def failed(_: Request, _error: Exception) -> Response:
        # Starlette raises the error again once this is sent, and the server logs it.
        return Problem(500).response()

    app.add_exception_handler(Problem, problem)
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, invalid)
    for error in UNAVAILABLE:
        app.add_exception_handler(error, unavailable)
    app.add_exception_handler(Exception, failed)

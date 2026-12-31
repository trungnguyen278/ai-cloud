# SPDX-License-Identifier: MIT
"""Redis, for what may be lost: nonces, rate limits (docs/decisions/0008-data-and-tokens.md),
and the queue of domain events (docs/decisions/0009-domain-events.md).

Every key starts with its module's name and a colon, so that the modules never meet in
the one keyspace.
"""

import ssl
from typing import Annotated

from pydantic import Field
from redis import exceptions
from redis.asyncio import Redis

from ai_cloud.shared.config import ConfigError, Settings

REDIS_URL_ENV = "AI_CLOUD_REDIS_URL"

_SCHEMES = ("redis://", "rediss://", "unix://")

# The errors by which redis-py says that Redis cannot serve now: no connection, its subclasses'
# LOADING included, or no answer in time (docs/decisions/0027-rates-without-redis.md); a server
# that is a replica, as during a failover, which refuses a write with READONLY, or that lost its
# primary and serves no read, with MASTERDOWN (docs/decisions/0029-a-database-that-cannot-serve.md);
# and a server at its maxmemory, which refuses a write with OOM until keys expire, as
# PostgreSQL's class 53 is (redis-py 8.2.1, redis/exceptions.py and redis/_parsers/base.py;
# Redis's replication docs and redis.conf, read 2026-12-26;
# docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md). What needs Redis then
# answers 503, with no Retry-After, as a rate that cannot count does. A code that gives back
# what it took before it passes the error on catches these; whether the error is an outage is
# unreachable's to say.
UNREACHABLE = (
    exceptions.ConnectionError,
    exceptions.TimeoutError,
    exceptions.ReadOnlyError,
    exceptions.MasterDownError,
    exceptions.OutOfMemoryError,
)

# The ConnectionErrors by which Redis refuses the cloud's credentials: AuthenticationError for
# WRONGPASS, NOAUTH, and a password given to a Redis that has none, and AuthorizationError,
# which only redis-py's check of a certificate's revocation raises. A user of Redis's who may
# not run a command, NOPERM, is a NoPermissionError, no ConnectionError: it is in neither tuple,
# and answers 500 as these do (redis-py 8.2.1, redis/exceptions.py, where both carry
# ExceptionType.AUTH, redis/_parsers/base.py and redis/ocsp.py, read 2026-12-31). The
# deployment's error, which waiting does not mend: redis-py's cluster client does not fail over
# for them either, "AuthenticationError and AuthorizationError subclass ConnectionError but
# cannot be repaired by a failover" (redis/asyncio/cluster.py, read 2026-12-26).
MISCONFIGURED = (exceptions.AuthenticationError, exceptions.AuthorizationError)


def unreachable(error: BaseException) -> bool:
    """Whether ``error`` says that Redis cannot serve now, so that what needs it answers 503:
    one of ``UNREACHABLE``, but not Redis refusing the cloud's credentials, nor a certificate
    of Redis's that does not verify, which redis-py raises as a ``ConnectionError`` from
    ``ssl``'s error (redis-py 8.2.1, redis/asyncio/connection.py, AbstractConnection.connect).
    Those are the deployment's errors, which answer 500 and are logged as the server's own
    (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    return (
        isinstance(error, UNREACHABLE)
        and not isinstance(error, MISCONFIGURED)
        and not isinstance(error.__cause__, ssl.SSLCertVerificationError)
    )


class RedisSettings(Settings):
    # Seconds to open a connection.
    connect_timeout: Annotated[float, Field(gt=0)]
    # Seconds to wait for an answer.
    timeout: Annotated[float, Field(gt=0)]
    # Connections each process may keep open.
    max_connections: Annotated[int, Field(ge=1)]


def redis_url(url: str) -> str:
    """``url``, a Redis URL from the environment. ``ConfigError`` if it is not one, without
    the URL, which may hold a password."""
    if not url.startswith(_SCHEMES):
        raise ConfigError(f"{REDIS_URL_ENV} must be a redis://, rediss:// or unix:// URL")
    return url


def create_redis(url: str, settings: RedisSettings) -> Redis:
    """A client for the Redis at ``url``, which connects when it is first used.
    ``ConfigError`` if ``url`` is not a Redis URL, without the URL, which may hold a
    password."""
    redis_url(url)
    try:
        return Redis.from_url(
            url,
            socket_connect_timeout=settings.connect_timeout,
            socket_timeout=settings.timeout,
            max_connections=settings.max_connections,
        )
    except ValueError:
        raise ConfigError(f"{REDIS_URL_ENV} is not a valid Redis URL") from None

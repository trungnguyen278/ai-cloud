# SPDX-License-Identifier: MIT
"""PostgreSQL, through SQLAlchemy's Core on asyncpg (docs/decisions/0008-data-and-tokens.md).

Each module declares its tables in a schema of its own, with ``metadata(schema)``, and
keeps its migrations beside them; ``ai-cloud migrate`` runs them all through the one
Alembic environment in ``migrations/``. Queries are SQL expressions, written where they
run. There are no ORM sessions.
"""

import logging
import math
import ssl
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import asyncpg
from pydantic import Field
from sqlalchemy import (
    ColumnElement,
    Connection,
    MetaData,
    Row,
    Select,
    Table,
    delete,
    event,
    select,
    tuple_,
)
from sqlalchemy.engine import URL, ExceptionContext, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

from ai_cloud.shared.config import ConfigError, Settings
from ai_cloud.shared.outages import OutageLog

log = logging.getLogger(__name__)

DATABASE_URL_ENV = "AI_CLOUD_DATABASE_URL"

# The driver: the URL in the environment names the database only (postgresql://).
DRIVER = "postgresql+asyncpg"

# Alembic's environment, which runs every module's migrations.
MIGRATIONS_ENVIRONMENT = Path(__file__).parent / "migrations"

# How many rows a migration that changes data reads at a time: one statement each, well within
# the command timeout, whatever the table's size. A migration runs alike on every deployment, so
# it is part of the migration, not a setting.
MIGRATION_BATCH = 1000

# Names for constraints and indexes, so that a migration names them alike on every
# database (SQLAlchemy, "Configuring Constraint Naming Conventions").
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


# The SQLSTATEs by which PostgreSQL says that it cannot serve now, whatever was asked: a
# connection that fails (class 08), resources that run out, its connections included (class 53),
# and a server that shuts down, crashed, or starts or recovers (57P01, 57P02 and 57P03)
# (PostgreSQL 18, Appendix A, read 2026-12-26). HikariCP drops a connection for class 08 and those
# three, and Spring reads classes 08 and 53 as a resource's failure
# (docs/decisions/0029-a-database-that-cannot-serve.md). So is a session that PostgreSQL ended
# since its transaction waited past idle_in_transaction_timeout (25P03): the connection is lost.
_CANNOT_SERVE_CLASSES = frozenset({"08", "53"})
_CANNOT_SERVE_STATES = frozenset({"25P03", "57P01", "57P02", "57P03"})


class DatabaseUnreachable(Exception):
    """PostgreSQL cannot serve now: no connection opens, or none is free in time, or the one in
    use is lost, or a statement gets no answer within its timeout. What needs it answers 503
    with no Retry-After, as while Redis cannot be reached
    (docs/decisions/0029-a-database-that-cannot-serve.md)."""


# The errors by which the engines say so, as shared.redis.UNREACHABLE says it of Redis.
UNREACHABLE = (DatabaseUnreachable,)


class DatabaseSettings(Settings):
    # Connections each process keeps open.
    pool_size: Annotated[int, Field(ge=1)]
    # Connections it may open beyond those, when they are all busy.
    max_overflow: Annotated[int, Field(ge=0)]
    # Seconds a request waits for a free connection before it fails.
    pool_timeout: Annotated[float, Field(gt=0)]
    # Seconds to open a connection.
    connect_timeout: Annotated[float, Field(gt=0)]
    # Seconds a statement may run before it is cancelled.
    command_timeout: Annotated[float, Field(gt=0)]
    # Seconds a transaction may wait for its client's next statement before PostgreSQL ends its
    # session.
    idle_in_transaction_timeout: Annotated[float, Field(gt=0)]


@dataclass(frozen=True)
class Migrations:
    """A module's tables and migrations, for ``ai-cloud migrate``."""

    # The module's schema, which is also its branch's label in Alembic.
    schema: str
    metadata: MetaData
    # Where its revisions are.
    directory: Path


def metadata(schema: str) -> MetaData:
    """The metadata a module declares its tables on, in its own ``schema``."""
    return MetaData(schema=schema, naming_convention=NAMING_CONVENTION)


def database_url(url: str) -> URL:
    """``url``, a ``postgresql://`` URL from the environment, with the cloud's driver.
    ``ConfigError`` if it is not one, without the URL, which holds a password."""
    try:
        parsed = make_url(url)
    except ArgumentError, ValueError:
        raise ConfigError(f"{DATABASE_URL_ENV} is not a URL") from None
    if parsed.drivername not in ("postgresql", "postgres", DRIVER):
        raise ConfigError(f"{DATABASE_URL_ENV} must be a postgresql:// URL")
    return parsed.set(drivername=DRIVER)


def create_engine(url: str, settings: DatabaseSettings, application_name: str) -> AsyncEngine:
    """An engine for the database at ``url``. It connects when it is first used, and
    ``application_name`` names its connections in PostgreSQL's own views."""
    engine = create_async_engine(
        database_url(url),
        poolclass=_Pool,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout,
        # A connection that the server closed, after a restart say, is replaced before a
        # request gets it.
        pool_pre_ping=True,
        # A statement's values stay out of its errors, which a log may hold: names, emails,
        # hashes of tokens. SQLAlchemy otherwise writes them into a StatementError's text
        # (create_engine's hide_parameters, SQLAlchemy 2.1.6).
        hide_parameters=True,
        connect_args={
            "timeout": settings.connect_timeout,
            "command_timeout": settings.command_timeout,
            "server_settings": {
                "application_name": application_name,
                # In whole milliseconds, of which 0 would be no limit (PostgreSQL 18, 19.11.1).
                "idle_in_transaction_session_timeout": str(
                    math.ceil(settings.idle_in_transaction_timeout * 1000)
                ),
            },
        },
    )
    event.listen(engine.sync_engine, "handle_error", _hide_detail)
    event.listen(engine.sync_engine, "handle_error", _unreachable, retval=True)
    return engine


class _Pool(AsyncAdaptedQueuePool):
    """The engine's pool, which raises ``DatabaseUnreachable`` for a connection that it cannot
    give: none opens, as when PostgreSQL's host refuses it, names no address or answers nothing
    within ``connect_timeout``; none is free within ``pool_timeout``; or PostgreSQL refuses it for
    now, as while it starts. It warns once for each cause while that lasts, and says when it
    gives one again, as the rates do of Redis
    (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md, decision 4)."""

    # Where SQLAlchemy's own lines of the pool go, such as "Pool disposed" at INFO: its own
    # logger, as SQLAlchemy names it for its own subclasses of Engine and Connection
    # (sqlalchemy/log.py, _qual_logger_name_for_cls, 2.1.6). Named after this module, they
    # went to the cloud's logger, which writes INFO, and into the operator commands' output.
    _sqla_logger_namespace = f"{AsyncAdaptedQueuePool.__module__}.{AsyncAdaptedQueuePool.__name__}"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Each pool its own, a pool that SQLAlchemy makes anew included (Pool.recreate).
        self._outage = OutageLog(
            log,
            "no connection to PostgreSQL can be had: what needs one fails until it can",
            "a connection to PostgreSQL can be had again",
        )

    def connect(self) -> PoolProxiedConnection:
        try:
            connection = super().connect()
        except Exception as error:
            if not _cannot_serve(error):
                raise
            self._outage.failed(error, _cause(error))
            raise DatabaseUnreachable("no connection to PostgreSQL can be had now") from error
        self._outage.served()
        return connection


def _unreachable(context: ExceptionContext) -> DatabaseUnreachable | None:
    """``DatabaseUnreachable`` for a statement that PostgreSQL could not serve: its connection
    lost, its server shutting down, or no answer within ``command_timeout``; logged each time,
    since each is a statement of its own. SQLAlchemy raises it in place of its own error, after
    it has dropped a lost connection (``handle_error``, SQLAlchemy 2.1.6).

    Not in the pool's pre-ping, whose failure SQLAlchemy reads itself, to open a new connection
    in place of a lost one; nor for what is not an ``Exception``, such as a task's cancellation,
    which SQLAlchemy counts as a lost connection, and which must go on as it is: a deadline's
    ``asyncio.timeout`` reads it."""
    error = context.original_exception
    if context.is_pre_ping or not isinstance(error, Exception):
        return None
    if not (context.is_disconnect or _cannot_serve(error)):
        return None
    log.warning(
        "PostgreSQL could not serve a statement", exc_info=error, extra={"cause": _cause(error)}
    )
    return DatabaseUnreachable("PostgreSQL could not serve a statement")


def _cannot_serve(error: BaseException) -> bool:
    """Whether ``error`` says that PostgreSQL cannot serve now: an ``OSError`` of the driver,
    such as a connection refused or a ``TimeoutError``, the pool's ``TimeoutError`` for no free
    connection, or one of the SQLSTATEs above.

    Not a certificate of PostgreSQL's that does not verify, by its name, its issuer or its
    dates, which asyncpg raises as ``ssl`` does, an ``OSError`` too, when the database's URL
    asks for ``verify-ca`` or ``verify-full`` (asyncpg 0.32, connect_utils.py,
    _create_ssl_connection): the deployment's error, which waiting does not mend, as a password
    refused is (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    if isinstance(error, OSError | PoolTimeout):
        return True
    state = getattr(error, "sqlstate", None)
    return isinstance(state, str) and (
        state[:2] in _CANNOT_SERVE_CLASSES or state in _CANNOT_SERVE_STATES
    )


def _cause(error: BaseException) -> str:
    """What a log says of ``error``'s cause, which names no value: its SQLSTATE, or its type."""
    state = getattr(error, "sqlstate", None)
    if isinstance(state, str):
        return state
    kind = type(error)
    return f"{kind.__module__}.{kind.__qualname__}"


def _hide_detail(context: ExceptionContext) -> None:
    """Keep the DETAIL that PostgreSQL adds out of a failed statement's errors, as
    ``hide_parameters`` keeps the statement's values out. The DETAIL of a constraint that fails
    holds the whole row, or the key. asyncpg's error keeps it and writes it into its text, which
    a traceback shows; SQLAlchemy's error of its DBAPI, raised from it, keeps a copy, its
    ``orig.detail``, which a reporter of errors could write (asyncpg 0.32, SQLAlchemy 2.1.6). Both
    lose it; what the cloud reads of an error, its SQLSTATE and its constraint's name, stays."""
    holders = (asyncpg.PostgresError, context.dialect.loaded_dbapi.Error)
    error: BaseException | None = context.original_exception
    while error is not None:
        if isinstance(error, holders):
            error.detail = None
        error = error.__cause__


def each_row(
    connection: Connection, query: Select[Any], *key: ColumnElement[Any]
) -> Iterator[Row[Any]]:
    """Each row that ``query`` selects, for a migration to change, in the order of ``key``: columns
    that ``query`` selects, unique together and indexed. ``MIGRATION_BATCH`` rows a statement, each
    batch those after the last row read (keyset pagination), which the index finds without reading
    those before."""
    after: Sequence[Any] | None = None
    while True:
        batch = query.order_by(*key).limit(MIGRATION_BATCH)
        if after is not None:
            batch = batch.where(tuple_(*key) > tuple_(*after))
        rows = connection.execute(batch).all()
        yield from rows
        if len(rows) < MIGRATION_BATCH:
            return
        last = rows[-1]._mapping
        after = [last[column] for column in key]


async def delete_some(
    connection: AsyncConnection, table: Table, *where: ColumnElement[bool], limit: int
) -> int:
    """Delete at most ``limit`` rows of ``table`` that match ``where``, of those that no other
    transaction holds; how many it deleted. It holds them first, by their primary key, and skips
    those it cannot hold at once (PostgreSQL's ``SKIP LOCKED``, for "multiple consumers
    accessing a queue-like table"): it never waits for a row, and two that delete at once share
    the rows. A row that a request holds, to use it or change it, stays for the next time."""
    key = list(table.primary_key.columns)
    held = await connection.execute(
        select(*key).where(*where).limit(limit).with_for_update(skip_locked=True)
    )
    rows = [tuple(row) for row in held]
    if rows:
        await connection.execute(delete(table).where(tuple_(*key).in_(rows)))
    return len(rows)

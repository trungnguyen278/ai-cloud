# SPDX-License-Identifier: MIT
"""PostgreSQL, through SQLAlchemy's Core on asyncpg (docs/decisions/0008-data-and-tokens.md).

Each module declares its tables in a schema of its own, with ``metadata(schema)``, and
keeps its migrations beside them; ``ai-cloud migrate`` runs them all through the one
Alembic environment in ``migrations/``. Queries are SQL expressions, written where they
run. There are no ORM sessions.
"""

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
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from ai_cloud.shared.config import ConfigError, Settings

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
            "server_settings": {"application_name": application_name},
        },
    )
    event.listen(engine.sync_engine, "handle_error", _hide_detail)
    return engine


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

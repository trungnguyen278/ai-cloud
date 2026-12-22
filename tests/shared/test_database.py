# SPDX-License-Identifier: MIT
import secrets
import traceback
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    Table,
    Text,
    create_engine,
    event,
    insert,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError, IntegrityError

from ai_cloud.shared import database
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.database import DatabaseSettings, database_url, each_row


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+asyncpg"])
def test_the_cloud_chooses_the_driver(scheme: str) -> None:
    url = database_url(f"{scheme}://user:hunter2@db:5432/cloud")
    assert url.drivername == "postgresql+asyncpg"
    assert (url.username, url.password, url.host, url.database) == (
        "user",
        "hunter2",
        "db",
        "cloud",
    )


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("mysql://user:hunter2@db/cloud", "must be a postgresql:// URL"),
        ("postgresql+psycopg://user:hunter2@db/cloud", "must be a postgresql:// URL"),
        ("user:hunter2 at db", "is not a URL"),
    ],
)
def test_another_url_is_refused_without_being_shown(url: str, problem: str) -> None:
    with pytest.raises(ConfigError, match=problem) as caught:
        database_url(url)
    assert "hunter2" not in str(caught.value)


@pytest.mark.parametrize("rows", [0, 1, 2, 3, 7])
def test_a_migration_reads_each_row_once_in_batches(
    monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    """In the order of a key of two columns, a batch of 2 at a time: one statement a batch, and
    one more when the last is full."""
    monkeypatch.setattr(database, "MIGRATION_BATCH", 2)
    table = Table("t", MetaData(), Column("a", Integer), Column("b", Integer), Column("c", Text))
    engine = create_engine("sqlite://")
    statements: list[str] = []
    try:
        with engine.connect() as connection:
            table.create(connection)
            kept = [{"a": n // 3, "b": -n, "c": str(n)} for n in range(rows)]
            if kept:
                connection.execute(insert(table), list(reversed(kept)))
            event.listen(
                connection, "before_cursor_execute", lambda *call: statements.append(call[2])
            )
            found = list(each_row(connection, select(table), table.c.a, table.c.b))
    finally:
        engine.dispose()
    expected = sorted(kept, key=lambda row: (row["a"], row["b"]))
    assert [row._asdict() for row in found] == expected
    assert len(statements) == rows // 2 + 1


@pytest.mark.anyio
async def test_a_statement_s_values_stay_out_of_its_errors(
    postgres_url: str, make_settings: Callable[[], Any]
) -> None:
    """A failed statement's error, which a log may hold, shows none of its values: names, emails,
    hashes of tokens (create_engine's hide_parameters)."""
    settings: DatabaseSettings = make_settings().database
    engine = database.create_engine(postgres_url, settings, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            with pytest.raises(DBAPIError) as raised:
                await connection.execute(
                    text("SELECT 1 / 0 WHERE CAST(:value AS text) IS NOT NULL"),
                    {"value": "Marker"},
                )
    finally:
        await engine.dispose()
    assert "division by zero" in str(raised.value)
    assert "Marker" not in str(raised.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("row", "code", "constraint"),
    [
        ({"name": "", "email": "{}"}, "23514", "named"),
        ({"name": None, "email": "{}"}, "23502", None),
        ({"name": "{}", "email": "kept"}, "23505", "one_email"),
        ({"name": "{}", "email": "{}", "home": "{}"}, "23503", "in_home"),
    ],
    ids=["check", "not null", "unique", "foreign key"],
)
async def test_what_postgresql_says_of_a_row_stays_out_of_its_error(
    postgres_url: str,
    make_settings: Callable[[], Any],
    row: dict[str, str | None],
    code: str,
    constraint: str | None,
) -> None:
    """The DETAIL of a constraint that fails holds the row, or its key: none of the errors that a
    log writes, each raised from the one before, shows it (ai-cloud#58's review, F1). The code
    still learns which constraint it was."""
    value = secrets.token_hex(8)  # in no line of the source, which a traceback quotes
    values = {"home": "kept", **row}
    given = {name: text and text.format(value) for name, text in values.items()}
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            for statement in (
                "CREATE TEMPORARY TABLE homes (name text PRIMARY KEY)",
                "CREATE TEMPORARY TABLE people (name text NOT NULL CONSTRAINT named"
                " CHECK (name <> ''), email text CONSTRAINT one_email UNIQUE,"
                " home text CONSTRAINT in_home REFERENCES homes)",
                "INSERT INTO homes VALUES ('kept')",
                "INSERT INTO people VALUES ('kept', 'kept', 'kept')",
            ):
                await connection.execute(text(statement))
            with pytest.raises(IntegrityError) as raised:
                await connection.execute(
                    text("INSERT INTO people (name, email, home) VALUES (:name, :email, :home)"),
                    given,
                )
    finally:
        await engine.dispose()
    written = "".join(traceback.format_exception(raised.value))
    assert "asyncpg.exceptions." in written  # PostgreSQL's own error, at the chain's start
    assert value not in written
    assert "DETAIL" not in written
    original = raised.value.orig
    assert original is not None
    assert getattr(original, "detail", "absent") is None  # SQLAlchemy's copy of it
    assert getattr(original, "sqlstate", None) == code
    assert getattr(original.__cause__, "constraint_name", None) == constraint

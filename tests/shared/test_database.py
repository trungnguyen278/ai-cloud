# SPDX-License-Identifier: MIT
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
from sqlalchemy.exc import DBAPIError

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

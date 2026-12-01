# SPDX-License-Identifier: MIT
"""The migrations, each test on a new database beside the tests' own."""

import asyncio
import shutil
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Column, Connection, Text, inspect, text

from ai_cloud.accounts.db.tables import MIGRATIONS as ACCOUNTS
from ai_cloud.devices.db.tables import MIGRATIONS as DEVICES
from ai_cloud.entry.migrate import MODULES, alembic_config, migrate, revise
from ai_cloud.shared.database import (
    DatabaseSettings,
    Migrations,
    create_engine,
    database_url,
    metadata,
)
from ai_cloud.updates.db.tables import MIGRATIONS as UPDATES

NAME = "migrations_test"


def _on(url: str, settings: DatabaseSettings, work: Callable[[Connection], Any]) -> Any:
    """``work``'s result, on a connection to ``url``, outside any transaction."""

    async def run() -> Any:
        engine = create_engine(url, settings, "ai-cloud tests")
        try:
            async with engine.connect() as connection:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                return await connection.run_sync(work)
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def settings(make_settings: Any) -> DatabaseSettings:
    return make_settings().database


@pytest.fixture
def fresh(postgres_url: str, settings: DatabaseSettings) -> Iterator[str]:
    """A new, empty database's URL."""

    def admin(statement: str) -> None:
        _on(postgres_url, settings, lambda connection: connection.execute(text(statement)))

    admin(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)")
    admin(f"CREATE DATABASE {NAME}")
    try:
        yield database_url(postgres_url).set(database=NAME).render_as_string(hide_password=False)
    finally:
        admin(f"DROP DATABASE IF EXISTS {NAME} WITH (FORCE)")


def _state(module: Migrations) -> Callable[[Connection], tuple[list[str], list[Any], list[str]]]:
    """What reads a module's tables, what they lack of what the module declares, and its
    branch's version."""

    def own(name: str | None, type_: str, _parents: dict[str, Any]) -> bool:
        return name == module.schema if type_ == "schema" else True

    def read(connection: Connection) -> tuple[list[str], list[Any], list[str]]:
        context = MigrationContext.configure(
            connection,
            opts={
                "include_schemas": True,
                "include_name": own,
                "version_table_schema": module.schema,
            },
        )
        differences = compare_metadata(context, module.metadata)
        tables = sorted(inspect(connection).get_table_names(schema=module.schema))
        versions = [
            row[0]
            for row in connection.execute(text(f"SELECT * FROM {module.schema}.alembic_version"))
        ]
        return tables, differences, versions

    return read


# Each module's tables, and its newest migration.
NEWEST = {
    ACCOUNTS.schema: (
        [
            "accounts",
            "alembic_version",
            "homes",
            "idempotency_keys",
            "identities",
            "invitations",
            "members",
            "outbox",
            "refresh_tokens",
            "sessions",
        ],
        "accounts_0004",
    ),
    DEVICES.schema: (
        ["alembic_version", "challenges", "devices", "idempotency_keys", "keys"],
        "devices_0004",
    ),
    UPDATES.schema: (["alembic_version", "link_lowests", "software_lowests"], "updates_0001"),
}


def test_every_module_migrates_to_what_its_tables_declare(
    fresh: str, settings: DatabaseSettings
) -> None:
    assert [module.schema for module in MODULES] == list(NEWEST)
    asyncio.run(migrate(fresh, settings))
    for module in MODULES:
        tables, differences, versions = _on(fresh, settings, _state(module))
        assert tables == NEWEST[module.schema][0]
        assert differences == [], module.schema
        # Its version table is in its own schema, and holds its branch alone.
        assert versions == [NEWEST[module.schema][1]]
    assert (
        _on(
            fresh,
            settings,
            lambda connection: inspect(connection).get_table_names(schema="public"),
        )
        == []
    )
    # Nothing to do the second time.
    asyncio.run(migrate(fresh, settings))
    for module in MODULES:
        assert _on(fresh, settings, _state(module))[2] == [NEWEST[module.schema][1]]


def test_a_device_registered_before_names_has_no_name(
    fresh: str, settings: DatabaseSettings
) -> None:
    device_id = uuid.uuid4()

    async def before() -> None:
        engine = create_engine(fresh, settings, "ai-cloud tests")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda sync: command.upgrade(
                        alembic_config(DEVICES, sync, MODULES), "devices_0002"
                    )
                )
                await connection.execute(
                    text(
                        "INSERT INTO devices.devices (id, home_id, create_time) "
                        "VALUES (:id, :home, now())"
                    ),
                    {"id": device_id, "home": uuid.uuid4()},
                )
        finally:
            await engine.dispose()

    asyncio.run(before())
    asyncio.run(migrate(fresh, settings))
    rows = _on(
        fresh,
        settings,
        lambda connection: connection.execute(
            text("SELECT id, name, version FROM devices.devices")
        ).all(),
    )
    # An app of 1.4 sent no name; its ETag is a new device's.
    assert [tuple(row) for row in rows] == [(device_id, None, 1)]
    # The default filled the rows there were, and went: each new row names its version.
    columns = _on(
        fresh,
        settings,
        lambda connection: inspect(connection).get_columns("devices", schema=DEVICES.schema),
    )
    [version] = [column for column in columns if column["name"] == "version"]
    assert version["default"] is None


def test_a_revision_is_written_from_what_the_tables_lack(
    fresh: str, settings: DatabaseSettings, tmp_path: Path
) -> None:
    asyncio.run(migrate(fresh, settings))
    directory = Path(shutil.copytree(ACCOUNTS.directory, tmp_path / "migrations"))
    tables = metadata(ACCOUNTS.schema)
    for table in ACCOUNTS.metadata.tables.values():
        table.to_metadata(tables)
    tables.tables["accounts.accounts"].append_column(Column("pronouns", Text))
    module = replace(ACCOUNTS, metadata=tables, directory=directory)
    written = asyncio.run(revise(fresh, settings, module, "Add pronouns", modules=[module]))
    assert written.parent == directory
    assert written.name.startswith("accounts_0005_")
    source = written.read_text(encoding="utf-8")
    assert source.startswith("# SPDX-License-Identifier: MIT\n")
    assert "revision = 'accounts_0005'" in source
    assert "down_revision = 'accounts_0004'" in source
    assert "op.add_column('accounts', sa.Column('pronouns'" in source

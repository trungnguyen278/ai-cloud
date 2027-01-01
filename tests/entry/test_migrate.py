# SPDX-License-Identifier: MIT
"""The migrations, each test on a new database beside the tests' own."""

import asyncio
import json
import shutil
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Column, Connection, Text, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import AddConstraint, CreateIndex

from ai_cloud.accounts.db.tables import MIGRATIONS as ACCOUNTS
from ai_cloud.conversation.db.tables import MIGRATIONS as CONVERSATION
from ai_cloud.devices.db.tables import MIGRATIONS as DEVICES
from ai_cloud.drop_ins.db.tables import MIGRATIONS as DROP_INS
from ai_cloud.entry.migrate import MODULES, alembic_config, migrate, revise
from ai_cloud.shared import database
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
        "accounts_0009",
    ),
    DEVICES.schema: (
        [
            "alembic_version",
            "capabilities",
            "challenges",
            "devices",
            "idempotency_keys",
            "keys",
            "outbox",
        ],
        "devices_0014",
    ),
    UPDATES.schema: (["alembic_version", "link_lowests", "software_lowests"], "updates_0001"),
    DROP_INS.schema: (["alembic_version", "drop_ins", "outbox", "switch"], "drop_ins_0004"),
    CONVERSATION.schema: (
        ["alembic_version", "conversations", "model_use", "outbox"],
        "conversation_0002",
    ),
}


def _predicates(
    module: Migrations,
) -> Callable[[Connection], tuple[dict[str, str], dict[str, str]]]:
    """What reads the predicates of a module's partial indexes, as PostgreSQL writes them: as
    migrated, and as its tables declare them, each built anew as a twin to be read."""

    def predicates(connection: Connection) -> dict[str, str]:
        rows = connection.execute(
            text(
                "SELECT c.relname, pg_get_expr(i.indpred, i.indrelid) FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indexrelid"
                " JOIN pg_namespace n ON n.oid = c.relnamespace"
                " WHERE n.nspname = :schema AND i.indpred IS NOT NULL"
            ),
            {"schema": module.schema},
        )
        return {name: predicate for name, predicate in rows}

    def read(connection: Connection) -> tuple[dict[str, str], dict[str, str]]:
        migrated, declared = predicates(connection), {}
        for table in module.metadata.tables.values():
            for index in table.indexes:
                if index.dialect_options["postgresql"]["where"] is None:
                    continue
                statement = str(CreateIndex(index).compile(dialect=connection.dialect))
                connection.execute(text(statement.replace(f" {index.name} ON ", " twin ON ", 1)))
                twin = predicates(connection)["twin"]
                connection.execute(text(f"DROP INDEX {module.schema}.twin"))
                declared[str(index.name)] = twin
        return migrated, declared

    return read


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


def test_each_partial_index_keeps_the_predicate_that_its_tables_declare(
    fresh: str, settings: DatabaseSettings
) -> None:
    """Alembic's comparison leaves an index's WHERE out: a migration that left it out passed
    the test above. PostgreSQL writes both predicates, which then match however each is
    spelt."""
    asyncio.run(migrate(fresh, settings))
    for module in MODULES:
        migrated, declared = _on(fresh, settings, _predicates(module))
        assert migrated == declared, module.schema


Checks = dict[tuple[str, str], str]


def _checks(module: Migrations) -> Callable[[Connection], tuple[Checks, Checks]]:
    """What reads the CHECKs of a module's tables, by table and name, as PostgreSQL writes
    them: as migrated, and as its tables declare them, each added anew as a twin to be read."""

    def checks(connection: Connection) -> Checks:
        rows = connection.execute(
            text(
                "SELECT t.relname, c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c"
                " JOIN pg_class t ON t.oid = c.conrelid"
                " JOIN pg_namespace n ON n.oid = t.relnamespace"
                " WHERE n.nspname = :schema AND c.contype = 'c'"
            ),
            {"schema": module.schema},
        )
        return {(table, name): definition for table, name, definition in rows}

    def read(connection: Connection) -> tuple[Checks, Checks]:
        migrated, declared = checks(connection), {}
        for table in module.metadata.tables.values():
            for check in table.constraints:
                if not isinstance(check, CheckConstraint):
                    continue
                statement = str(AddConstraint(check).compile(dialect=connection.dialect))
                twin = statement.replace(f" CONSTRAINT {check.name} ", " CONSTRAINT twin ", 1)
                connection.execute(text(twin))
                declared[(table.name, str(check.name))] = checks(connection)[(table.name, "twin")]
                connection.execute(text(f"ALTER TABLE {table.fullname} DROP CONSTRAINT twin"))
        return migrated, declared

    return read


# The revision before the renames of each module's CHECKs that the naming convention named
# twice, and the names that they had there, by the names that their tables declare.
DOUBLED = {
    ACCOUNTS: (
        "accounts_0008",
        {"ck_members_role_with_account": "ck_members_ck_members_role_with_account"},
    ),
    DROP_INS: (
        "drop_ins_0003",
        {
            "ck_switch_one_row": "ck_switch_ck_switch_one_row",
            "ck_drop_ins_ended_with_reason": "ck_drop_ins_ck_drop_ins_ended_with_reason",
        },
    ),
}


def test_each_check_keeps_the_name_and_the_condition_that_its_tables_declare(
    fresh: str, settings: DatabaseSettings
) -> None:
    """Alembic's comparison leaves CHECKs out: a migration whose CHECK the naming convention
    named twice passed the test above (the review of #80). accounts_0009 and drop_ins_0004
    rename those, and their downgrades give the names back."""
    asyncio.run(migrate(fresh, settings))
    for module in MODULES:
        migrated, declared = _on(fresh, settings, _checks(module))
        assert migrated == declared, module.schema
    for module, (before, doubled) in DOUBLED.items():
        _downgraded(fresh, settings, module, before)
        migrated, declared = _on(fresh, settings, _checks(module))
        then = {(table, doubled.get(name, name)): kept for (table, name), kept in declared.items()}
        assert migrated == then, module.schema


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


RLO, PDI, LS = chr(0x202E), chr(0x2069), chr(0x2028)  # an override, an isolate's end, a break
ZWSP, FILLER, BRAILLE = chr(0x200B), chr(0x3164), chr(0x2800)  # each shows nothing
VS16 = chr(0xFE0F)  # a variation selector
TAG_X = chr(0xE0078)  # a tag, outside a flag
IDEOGRAPHIC_SPACE = chr(0x3000)  # white space, which a kept name loses at its ends


def _insert(connection: Connection, table: str, **row: Any) -> None:
    columns = ", ".join(row)
    values = ", ".join(f":{column}" for column in row)
    connection.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({values})"), row)


def _kept_at(
    url: str,
    settings: DatabaseSettings,
    steps: list[tuple[Migrations, str, Callable[[Connection], None]]],
) -> None:
    """Each module of ``steps`` migrated to its revision, then given its rows."""

    async def run() -> None:
        engine = create_engine(url, settings, "ai-cloud tests")
        try:
            async with engine.begin() as connection:
                for module, revision, rows in steps:
                    await connection.run_sync(
                        lambda sync, module=module, revision=revision: command.upgrade(
                            alembic_config(module, sync, MODULES), revision
                        )
                    )
                    await connection.run_sync(rows)
        finally:
            await engine.dispose()

    asyncio.run(run())


def _rows(url: str, settings: DatabaseSettings, query: str) -> dict[Any, tuple[Any, ...]]:
    """The rows of ``query``, by their first column, an id."""
    found = _on(url, settings, lambda connection: connection.execute(text(query)).all())
    return {uuid.UUID(str(row[0])): tuple(row[1:]) for row in found}


def test_the_names_kept_before_their_rules_are_cleaned(
    fresh: str, settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each name and label that breaks the app API's rules of names, cleaned as its Names say,
    with a new version; and each that meets them, as it was (ai-platform's ADR-0021, decision 2).
    Two rows a batch, so that each table takes several.
    """
    monkeypatch.setattr(database, "MIGRATION_BATCH", 2)
    ids = {name: uuid.uuid4() for name in ("linh", "minh", "an", "nameless", "mailless")}
    homes = {name: uuid.uuid4() for name in ("kept", "broken", "blank", "german", "renamed")}
    people = {name: uuid.uuid4() for name in ("linh", "minh", "ba", "blank", "tagged", "guest")}
    sessions = {name: uuid.uuid4() for name in ("kept", "broken", "blank", "none")}
    devices = {name: uuid.uuid4() for name in ("kept", "broken", "blank", "none")}
    keys = {
        name: uuid.uuid4()
        for name in ("home", "blank-home", "renamed-home", "kept", "person", "blank", "guest")
    }
    moment = datetime.now(UTC)

    def accounts(connection: Connection) -> None:
        for name, display_name, email, languages, version in [
            ("linh", "Linh", "linh@example.com", ["vi"], 3),
            ("minh", RLO + "Minh\n", "minh@example.com", ["vi"], 1),
            ("an", ZWSP, "an.nguyen@example.com", ["en"], 1),
            ("nameless", ZWSP, None, ["vi"], 1),
            ("mailless", " ", ZWSP + "@example.com", ["fr", "en"], 1),
        ]:
            _insert(
                connection,
                "accounts.accounts",
                id=ids[name],
                display_name=display_name,
                email=email,
                languages=languages,
                version=version,
                create_time=moment,
            )
        for name, home_name, languages in [
            ("kept", "Nhà Linh", ["vi"]),
            ("broken", "Nhà" + LS + "Minh", ["vi"]),
            ("blank", FILLER, ["vi", "en"]),
            ("german", ZWSP, ["de"]),
            ("renamed", "Beach house", ["en"]),
        ]:
            _insert(
                connection,
                "accounts.homes",
                id=homes[name],
                name=home_name,
                time_zone="Asia/Ho_Chi_Minh",
                languages=languages,
                version=1,
                create_time=moment,
            )
        for name, home, account, display_name, role in [
            ("linh", "kept", "linh", "Linh", "owner"),
            ("minh", "kept", "minh", ZWSP, "member"),
            ("ba", "kept", None, VS16 + VS16 + "Bà", None),
            ("blank", "blank", None, BRAILLE, None),
            ("tagged", "broken", "nameless", "Bi" + TAG_X, "owner"),
            ("guest", "renamed", None, "Anna", None),
        ]:
            _insert(
                connection,
                "accounts.members",
                id=people[name],
                home_id=homes[home],
                account_id=account and ids[account],
                display_name=display_name,
                role=role,
                version=1,
                create_time=moment,
            )
        for name, label in [
            ("kept", "Pixel 8"),
            ("broken", "Pixel" + RLO + " 8"),
            ("blank", ZWSP),
            ("none", None),
        ]:
            _insert(
                connection,
                "accounts.sessions",
                id=sessions[name],
                account_id=ids["linh"],
                client_id="ai-app",
                label=label,
                create_time=moment,
                last_use_time=moment,
            )
        # The first answers to a home's creation and a profile's, kept for retries.
        for name, person, answer in [
            ("home", "tagged", {"id": str(homes["broken"]), "name": "Nhà" + LS + "Minh"}),
            ("blank-home", "blank", {"id": str(homes["blank"]), "name": FILLER}),
            # Each renamed since, in a home whose languages are not those of the account.
            ("renamed-home", "guest", {"id": str(homes["renamed"]), "name": ZWSP}),
            ("guest", "guest", {"id": str(people["guest"]), "display_name": BRAILLE}),
            ("kept", "linh", {"id": str(homes["kept"]), "name": "Nhà Linh"}),
            ("person", "ba", {"id": str(people["ba"]), "display_name": VS16 + "Bà"}),
            ("blank", "blank", {"id": str(people["blank"]), "display_name": BRAILLE}),
        ]:
            _insert(
                connection,
                "accounts.idempotency_keys",
                account_id=ids["linh"],
                key=keys[name],
                fingerprint=b"f",
                member_id=people[person],
                answer=json.dumps(answer),
                create_time=moment,
            )

    def devices_of(connection: Connection) -> None:
        for name, device_name, version in [
            ("kept", "Robot", 1),
            ("broken", "Ro" + RLO + "bot", 4),
            ("blank", ZWSP, 1),
            ("none", None, 1),
        ]:
            _insert(
                connection,
                "devices.devices",
                id=devices[name],
                home_id=homes["kept"],
                create_time=moment,
                name=device_name,
                version=version,
            )
        for name, device_name in [("broken", "Ro" + RLO + "bot"), ("blank", ZWSP)]:
            _insert(
                connection,
                "devices.idempotency_keys",
                account_id=ids["linh"],
                key=uuid.uuid4(),
                fingerprint=b"f",
                home_id=homes["kept"],
                device_id=devices[name],
                status=201,
                answer=json.dumps({"id": str(devices[name]), "name": device_name, "version": 1}),
                create_time=moment,
            )

    _kept_at(
        fresh,
        settings,
        [(ACCOUNTS, "accounts_0004", accounts), (DEVICES, "devices_0004", devices_of)],
    )
    asyncio.run(migrate(fresh, settings))

    def rows(query: str) -> dict[Any, tuple[Any, ...]]:
        return _rows(fresh, settings, query)

    assert rows("SELECT id, display_name, version FROM accounts.accounts") == {
        ids["linh"]: ("Linh", 3),
        # Its break shows as a space, which the trim removes (the app API 1.15).
        ids["minh"]: ("Minh", 2),
        # Without a name that shows, the email's before the @, or else the word for a person.
        ids["an"]: ("an.nguyen", 2),
        ids["nameless"]: ("Người", 2),
        ids["mailless"]: ("Person", 2),
    }
    assert rows("SELECT id, name, version FROM accounts.homes") == {
        homes["kept"]: ("Nhà Linh", 1),
        homes["broken"]: ("Nhà Minh", 2),
        # The word for a home, in the first of its languages that the catalogs have.
        homes["blank"]: ("Nhà", 2),
        homes["german"]: ("Home", 2),
        homes["renamed"]: ("Beach house", 1),
    }
    assert rows("SELECT id, display_name, version FROM accounts.members") == {
        people["linh"]: ("Linh", 1),
        # A person's name is their account's, a profile's the word for a person.
        people["minh"]: ("Minh", 2),
        people["ba"]: ("Bà", 2),
        people["blank"]: ("Người", 2),
        people["tagged"]: ("Bi", 2),
        people["guest"]: ("Anna", 1),
    }
    assert rows("SELECT id, label FROM accounts.sessions") == {
        sessions["kept"]: ("Pixel 8",),
        sessions["broken"]: ("Pixel 8",),
        sessions["blank"]: (None,),
        sessions["none"]: (None,),
    }
    answers = rows("SELECT key, answer FROM accounts.idempotency_keys")
    assert {key: answer for key, (answer,) in answers.items()} == {
        keys["home"]: {"id": str(homes["broken"]), "name": "Nhà Minh"},
        # One that shows nothing is the word for its kind, in its home's languages.
        keys["blank-home"]: {"id": str(homes["blank"]), "name": "Nhà"},
        # Not the name that it has now, which the app API 1.14 gave, nor in its account's.
        keys["renamed-home"]: {"id": str(homes["renamed"]), "name": "Home"},
        keys["guest"]: {"id": str(people["guest"]), "display_name": "Person"},
        keys["kept"]: {"id": str(homes["kept"]), "name": "Nhà Linh"},
        keys["person"]: {"id": str(people["ba"]), "display_name": "Bà"},
        keys["blank"]: {"id": str(people["blank"]), "display_name": "Người"},
    }
    assert rows("SELECT id, name, version FROM devices.devices") == {
        devices["kept"]: ("Robot", 1),
        devices["broken"]: ("Robot", 5),
        # A device without a name, which the app names for its kind.
        devices["blank"]: (None, 2),
        devices["none"]: (None, 1),
    }
    answers = rows("SELECT device_id, answer FROM devices.idempotency_keys")
    assert {key: answer for key, (answer,) in answers.items()} == {
        devices["broken"]: {"id": str(devices["broken"]), "name": "Robot", "version": 1},
        devices["blank"]: {"id": str(devices["blank"]), "version": 1},
    }


def test_the_names_kept_before_their_trim_are_trimmed(
    fresh: str, settings: DatabaseSettings
) -> None:
    """Each name and label that a request set under the app API 1.14 with white space at its ends,
    which met its rules, trimmed with a new version, as the cloud keeps names since 1.15; and each
    without, as it was (ai-platform's ADR-0021, decision 2, revised on 2026-12-18)."""
    ids = {name: uuid.uuid4() for name in ("linh", "an")}
    homes = {name: uuid.uuid4() for name in ("spaced", "kept")}
    people = {name: uuid.uuid4() for name in ("linh", "ba")}
    sessions = {name: uuid.uuid4() for name in ("spaced", "kept")}
    devices = {name: uuid.uuid4() for name in ("spaced", "kept")}
    keys = {name: uuid.uuid4() for name in ("home", "person")}
    moment = datetime.now(UTC)

    def accounts(connection: Connection) -> None:
        for name, display_name, version in [("linh", "Linh Nguyễn ", 2), ("an", "An", 1)]:
            _insert(
                connection,
                "accounts.accounts",
                id=ids[name],
                display_name=display_name,
                languages=["vi"],
                version=version,
                create_time=moment,
            )
        for name, home_name in [("spaced", IDEOGRAPHIC_SPACE + "Nhà Linh"), ("kept", "Nhà An")]:
            _insert(
                connection,
                "accounts.homes",
                id=homes[name],
                name=home_name,
                time_zone="Asia/Ho_Chi_Minh",
                languages=["vi"],
                version=1,
                create_time=moment,
            )
        for name, account, display_name, role in [
            ("linh", "linh", " Linh ", "owner"),
            ("ba", None, " " + VS16 + "Bà", None),
        ]:
            _insert(
                connection,
                "accounts.members",
                id=people[name],
                home_id=homes["spaced"],
                account_id=account and ids[account],
                display_name=display_name,
                role=role,
                version=1,
                create_time=moment,
            )
        for name, label in [("spaced", "Pixel 8 "), ("kept", "Pixel 8")]:
            _insert(
                connection,
                "accounts.sessions",
                id=sessions[name],
                account_id=ids["linh"],
                client_id="ai-app",
                label=label,
                create_time=moment,
                last_use_time=moment,
            )
        for name, person, answer in [
            ("home", "linh", {"id": str(homes["spaced"]), "name": IDEOGRAPHIC_SPACE + "Nhà Linh"}),
            ("person", "ba", {"id": str(people["ba"]), "display_name": " " + VS16 + "Bà"}),
        ]:
            _insert(
                connection,
                "accounts.idempotency_keys",
                account_id=ids["linh"],
                key=keys[name],
                fingerprint=b"f",
                member_id=people[person],
                answer=json.dumps(answer),
                create_time=moment,
            )

    def devices_of(connection: Connection) -> None:
        for name, device_name in [("spaced", " Robot "), ("kept", "Robot")]:
            _insert(
                connection,
                "devices.devices",
                id=devices[name],
                home_id=homes["spaced"],
                create_time=moment,
                name=device_name,
                version=3,
            )
        _insert(
            connection,
            "devices.idempotency_keys",
            account_id=ids["linh"],
            key=uuid.uuid4(),
            fingerprint=b"f",
            home_id=homes["spaced"],
            device_id=devices["spaced"],
            status=201,
            answer=json.dumps({"id": str(devices["spaced"]), "name": " Robot ", "version": 1}),
            create_time=moment,
        )

    _kept_at(
        fresh,
        settings,
        [(ACCOUNTS, "accounts_0005", accounts), (DEVICES, "devices_0005", devices_of)],
    )
    asyncio.run(migrate(fresh, settings))

    def rows(query: str) -> dict[Any, tuple[Any, ...]]:
        return _rows(fresh, settings, query)

    assert rows("SELECT id, display_name, version FROM accounts.accounts") == {
        ids["linh"]: ("Linh Nguyễn", 3),
        ids["an"]: ("An", 1),
    }
    assert rows("SELECT id, name, version FROM accounts.homes") == {
        homes["spaced"]: ("Nhà Linh", 2),
        homes["kept"]: ("Nhà An", 1),
    }
    assert rows("SELECT id, display_name, version FROM accounts.members") == {
        people["linh"]: ("Linh", 2),
        # A selector at the start goes with the white space before it.
        people["ba"]: ("Bà", 2),
    }
    assert rows("SELECT id, label FROM accounts.sessions") == {
        sessions["spaced"]: ("Pixel 8",),
        sessions["kept"]: ("Pixel 8",),
    }
    answers = rows("SELECT key, answer FROM accounts.idempotency_keys")
    assert {key: answer for key, (answer,) in answers.items()} == {
        keys["home"]: {"id": str(homes["spaced"]), "name": "Nhà Linh"},
        keys["person"]: {"id": str(people["ba"]), "display_name": "Bà"},
    }
    assert rows("SELECT id, name, version FROM devices.devices") == {
        devices["spaced"]: ("Robot", 4),
        devices["kept"]: ("Robot", 3),
    }
    answers = rows("SELECT device_id, answer FROM devices.idempotency_keys")
    assert {key: answer for key, (answer,) in answers.items()} == {
        devices["spaced"]: {"id": str(devices["spaced"]), "name": "Robot", "version": 1},
    }


def _downgraded(url: str, settings: DatabaseSettings, module: Migrations, revision: str) -> None:
    """``module`` migrated down to ``revision``."""

    async def run() -> None:
        engine = create_engine(url, settings, "ai-cloud tests")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(
                    lambda sync: command.downgrade(alembic_config(module, sync, MODULES), revision)
                )
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_the_admins_become_members(
    fresh: str, settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """accounts_0008 makes each admin a member, a change to their ETag, and the invitations
    that they made and nobody used go, as demoting an admin did (ai-platform ADR-0028); then a
    role is the owner's or a member's. Two rows a batch, so that the admins take several.
    """
    monkeypatch.setattr(database, "MIGRATION_BATCH", 2)
    roles = {
        "linh": ("first", "owner"),
        "an": ("first", "admin"),
        "minh": ("first", "member"),
        "bao": ("first", "admin"),
        "chi": ("second", "owner"),
        "dung": ("second", "admin"),
        "giang": ("second", "member"),
    }
    homes = {name: uuid.uuid4() for name in ("first", "second")}
    accounts = {name: uuid.uuid4() for name in roles}
    people = {name: uuid.uuid4() for name in [*roles, "be"]}
    # Each invitation's maker, and the person it brought in.
    made = {
        "linh's": ("linh", None),
        "an's": ("an", None),
        "an's used": ("an", "minh"),
        "bao's": ("bao", None),
        "chi's": ("chi", None),
        "dung's": ("dung", None),
        "dung's used": ("dung", "giang"),
    }
    invitations = {name: uuid.uuid4() for name in made}
    moment = datetime.now(UTC)

    def rows(connection: Connection) -> None:
        for name, account in accounts.items():
            _insert(
                connection,
                "accounts.accounts",
                id=account,
                display_name=name,
                languages=["vi"],
                version=1,
                create_time=moment,
            )
        for name, home in homes.items():
            _insert(
                connection,
                "accounts.homes",
                id=home,
                name=name,
                time_zone="Asia/Ho_Chi_Minh",
                languages=["vi"],
                version=1,
                create_time=moment,
            )
        for name, (home, role) in roles.items():
            _insert(
                connection,
                "accounts.members",
                id=people[name],
                home_id=homes[home],
                account_id=accounts[name],
                display_name=name,
                role=role,
                version=1,
                create_time=moment,
            )
        # A profile, whose role is none.
        _insert(
            connection,
            "accounts.members",
            id=people["be"],
            home_id=homes["first"],
            account_id=None,
            display_name="be",
            role=None,
            version=1,
            create_time=moment,
        )
        for name, (by, used_by) in made.items():
            _insert(
                connection,
                "accounts.invitations",
                id=invitations[name],
                code_hash=name.encode(),
                home_id=homes[roles[by][0]],
                invited_by=people[by],
                create_time=moment,
                expire_time=moment + timedelta(days=1),
                used_by=used_by and people[used_by],
            )

    _kept_at(fresh, settings, [(ACCOUNTS, "accounts_0007", rows)])
    asyncio.run(migrate(fresh, settings))
    assert _rows(fresh, settings, "SELECT id, role, version FROM accounts.members") == {
        people["linh"]: ("owner", 1),
        people["an"]: ("member", 2),
        people["minh"]: ("member", 1),
        people["bao"]: ("member", 2),
        people["chi"]: ("owner", 1),
        people["dung"]: ("member", 2),
        people["giang"]: ("member", 1),
        people["be"]: (None, 1),
    }
    kept = _rows(fresh, settings, "SELECT id, invited_by FROM accounts.invitations")
    assert kept == {
        invitations[name]: (people[made[name][0]],)
        for name in ("linh's", "an's used", "chi's", "dung's used")
    }

    def promote(connection: Connection) -> None:
        connection.execute(
            text("UPDATE accounts.members SET role = 'admin' WHERE id = :id"),
            {"id": people["minh"]},
        )

    # The CHECK refuses an admin, by the name that the tables declare.
    with pytest.raises(IntegrityError) as refused:
        _on(fresh, settings, promote)
    original = refused.value.orig
    assert original is not None
    assert getattr(original.__cause__, "constraint_name", None) == "ck_members_role_known"
    # Its downgrade drops it by that name, and keeps the members.
    _downgraded(fresh, settings, ACCOUNTS, "accounts_0007")
    _on(fresh, settings, promote)
    assert _rows(fresh, settings, "SELECT id, role FROM accounts.members WHERE role = 'admin'") == {
        people["minh"]: ("admin",)
    }


def test_the_choices_that_the_kept_reports_hold_are_their_owners(
    fresh: str, settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report kept before the cloud link 3.12 names no default, so each choice that it holds
    is its owner's (A device that lost its data). Two rows a batch, so that they take several.
    """
    monkeypatch.setattr(database, "MIGRATION_BATCH", 2)
    install = {"version": "0.5.0", "state": "downloading"}
    reports: dict[str, tuple[dict[str, Any] | None, tuple[str | None, bool | None]]] = {
        "both": ({"channel": "beta", "channels": ["beta"], "automatic": False}, ("beta", False)),
        "on": ({"channel": "stable", "automatic": True, "install": install}, ("stable", True)),
        "channel": ({"channel": "beta", "available": "0.5.0"}, ("beta", None)),
        "automatic": ({"automatic": False}, (None, False)),
        "neither": ({"available": "0.5.0"}, (None, None)),
        "none": (None, (None, None)),
    }
    ids = {name: uuid.uuid4() for name in reports}
    moment = datetime.now(UTC)

    def rows(connection: Connection) -> None:
        for name, (report, _) in reports.items():
            _insert(
                connection,
                "devices.devices",
                id=ids[name],
                home_id=uuid.uuid4(),
                create_time=moment,
                version=3,
                update_report=None if report is None else json.dumps(report),
            )

    _kept_at(fresh, settings, [(DEVICES, "devices_0006", rows)])
    asyncio.run(migrate(fresh, settings))
    kept = _rows(
        fresh,
        settings,
        "SELECT id, chosen_channel, chosen_automatic, update_report, version FROM devices.devices",
    )
    # The report stays the app's, and the ETag with it.
    assert kept == {ids[name]: (*chosen, report, 3) for name, (report, chosen) in reports.items()}


def test_a_kept_device_s_session_is_its_link_as_far_as_the_cloud_speaks(
    fresh: str, settings: DatabaseSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device kept before its session had a column last spoke the version of its link, held
    to the most the cloud spoke then: 3.16. Two rows a batch, so that they take several."""
    monkeypatch.setattr(database, "MIGRATION_BATCH", 2)
    links: dict[str, tuple[tuple[int, int] | None, tuple[int | None, int | None]]] = {
        "spoken": ((3, 16), (3, 16)),
        "newer": ((3, 18), (3, 16)),
        "older": ((3, 14), (3, 14)),
        "oldest": ((3, 0), (3, 0)),
        "none": (None, (None, None)),
    }
    ids = {name: uuid.uuid4() for name in links}
    moment = datetime.now(UTC)

    def rows(connection: Connection) -> None:
        for name, (link, _) in links.items():
            _insert(
                connection,
                "devices.devices",
                id=ids[name],
                home_id=uuid.uuid4(),
                create_time=moment,
                version=3,
                link_major=None if link is None else link[0],
                link_minor=None if link is None else link[1],
            )

    _kept_at(fresh, settings, [(DEVICES, "devices_0010", rows)])
    asyncio.run(migrate(fresh, settings))
    kept = _rows(
        fresh,
        settings,
        "SELECT id, session_major, session_minor, link_major, link_minor, version"
        " FROM devices.devices",
    )
    # The link stays as it was, and the ETag with it.
    assert kept == {
        ids[name]: (*session, *(link or (None, None)), 3) for name, (link, session) in links.items()
    }


def test_a_device_kept_before_its_registration_was_recorded_is_never_held(
    fresh: str, settings: DatabaseSettings
) -> None:
    """A device bound before the cloud kept a registration's jti has none recorded, which the
    cloud link 3.17 never holds (Held for its home): it is not held, nor has it named one, and
    its ETag stays."""
    device_id = uuid.uuid4()

    def rows(connection: Connection) -> None:
        _insert(
            connection,
            "devices.devices",
            id=device_id,
            home_id=uuid.uuid4(),
            create_time=datetime.now(UTC),
            version=3,
        )

    _kept_at(fresh, settings, [(DEVICES, "devices_0011", rows)])
    asyncio.run(migrate(fresh, settings))
    kept = _rows(
        fresh,
        settings,
        "SELECT id, registration_hash, registration_named, held, held_registration_hash, version"
        " FROM devices.devices",
    )
    assert kept == {device_id: (None, False, False, None, 3)}
    # The CHECKs refuse a bond that holds or names what no registration recorded, and one that
    # keeps what a held request named while the device is not held, by the names that the
    # tables declare.
    for change, constraint in (
        ("held = true", "ck_devices_held_bound"),
        ("registration_named = true", "ck_devices_held_bound"),
        ("held_registration_hash = 'x'::bytea", "ck_devices_held_names"),
    ):

        def broken(connection: Connection, change: str = change) -> None:
            connection.execute(text(f"UPDATE devices.devices SET {change}"))

        with pytest.raises(IntegrityError) as refused:
            _on(fresh, settings, broken)
        original = refused.value.orig
        assert original is not None
        assert getattr(original.__cause__, "constraint_name", None) == constraint
    # Its downgrade drops them by those names, and keeps the device.
    _downgraded(fresh, settings, DEVICES, "devices_0011")
    assert _rows(fresh, settings, "SELECT id, version FROM devices.devices") == {device_id: (3,)}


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
    assert written.name.startswith("accounts_0010_")
    source = written.read_text(encoding="utf-8")
    assert source.startswith("# SPDX-License-Identifier: MIT\n")
    assert "revision = 'accounts_0010'" in source
    assert "down_revision = 'accounts_0009'" in source
    assert "op.add_column('accounts', sa.Column('pronouns'" in source

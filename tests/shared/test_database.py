# SPDX-License-Identifier: MIT
import asyncio
import logging
import secrets
import ssl
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import tls
from outage import DatabaseOutage, ended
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
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

from ai_cloud.shared import database
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.database import (
    DatabaseSettings,
    DatabaseUnreachable,
    database_url,
    each_row,
)

# What the engines' pools say as PostgreSQL stops giving connections, and gives them again.
NONE_HAD = "no connection to PostgreSQL can be had: what needs one fails until it can"
HAD_AGAIN = "a connection to PostgreSQL can be had again"
NOT_SERVED = "PostgreSQL could not serve a statement"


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


# PostgreSQL that cannot serve now (docs/decisions/0029-a-database-that-cannot-serve.md).


def logged(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, str | None]]:
    """What the engines have logged: each record's level, message and cause."""
    return [
        (record.levelno, record.getMessage(), getattr(record, "cause", None))
        for record in caplog.records
        if record.name == database.__name__
    ]


def carried(caplog: pytest.LogCaptureFixture) -> list[BaseException | None]:
    """The error that each of the engines' records carries, for its traceback."""
    return [
        record.exc_info[1] if record.exc_info else None
        for record in caplog.records
        if record.name == database.__name__
    ]


async def served(engine: AsyncEngine) -> bool:
    """Whether ``engine`` gets an answer from PostgreSQL."""
    async with engine.connect() as connection:
        return await connection.scalar(select(1)) == 1


@pytest.mark.anyio
async def test_the_pool_writes_its_own_lines_where_sqlalchemy_does(
    postgres_url: str, make_settings: Callable[..., Any]
) -> None:
    """SQLAlchemy's lines of the pool, such as "Pool disposed" at INFO, go to SQLAlchemy's
    logger, which the cloud keeps at WARNING: under the cloud's, they filled the operator
    commands' output."""
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        assert engine.pool.logger.name == "sqlalchemy.pool.impl.AsyncAdaptedQueuePool"
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_while_no_connection_opens_the_engine_says_so_once(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing listens where PostgreSQL should: DatabaseUnreachable, raised from the driver's
    own error, of which the pool warns once while it lasts, and which it says has ended."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    outage = DatabaseOutage()
    settings = make_settings().database
    engine = outage.watch(database.create_engine(postgres_url, settings, "ai-cloud tests"))
    causes = []
    try:
        outage.cut()
        for _ in range(2):
            with pytest.raises(DatabaseUnreachable) as raised:
                async with engine.connect():
                    pass
            causes.append(raised.value.__cause__)
        assert all(isinstance(cause, ConnectionRefusedError) for cause in causes)
        outage.mend()
        assert await served(engine)
        assert await served(engine)
    finally:
        await engine.dispose()
    assert logged(caplog) == [
        (logging.WARNING, NONE_HAD, "builtins.ConnectionRefusedError"),
        (logging.INFO, HAD_AGAIN, None),
    ]
    [warned, _] = carried(caplog)
    assert warned is causes[0]


@pytest.mark.anyio
async def test_a_pool_with_no_connection_free_in_time_says_so_as_its_cause_changes(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Every connection busy past pool_timeout: DatabaseUnreachable, from the pool's own
    TimeoutError. Then PostgreSQL stops, which ends the connection that the pool holds, and
    nothing listens where it was: its ping finds the connection lost, and no other opens. The
    pool warns again, of the new cause."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    outage = DatabaseOutage()
    changes = {"pool_size": 1, "max_overflow": 0, "pool_timeout": 0.1}
    settings = make_settings(database=changes).database
    name = "ai-cloud busy"
    engine = outage.watch(database.create_engine(postgres_url, settings, name))
    try:
        async with engine.connect() as held:
            await held.scalar(select(1))
            with pytest.raises(DatabaseUnreachable) as busy:
                async with engine.connect():
                    pass
        assert isinstance(busy.value.__cause__, PoolTimeout)
        outage.cut()
        await ended(postgres_url, settings, name)
        with pytest.raises(DatabaseUnreachable) as gone:
            async with engine.connect():
                pass
        assert isinstance(gone.value.__cause__, ConnectionRefusedError)
        outage.mend()
        assert await served(engine)
    finally:
        await engine.dispose()
    assert logged(caplog) == [
        (logging.WARNING, NONE_HAD, "sqlalchemy.exc.TimeoutError"),
        (logging.WARNING, NONE_HAD, "builtins.ConnectionRefusedError"),
        (logging.INFO, HAD_AGAIN, None),
    ]


@pytest.mark.anyio
async def test_a_connection_that_postgresql_ended_is_replaced_before_it_is_used(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """PostgreSQL's restart ends the connections that the pool holds: the ping of the next
    checkout finds its connection lost, and the pool opens another, which serves
    (pool_pre_ping). Nothing says that PostgreSQL could not serve."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    settings = make_settings().database
    name = "ai-cloud restarted"
    engine = database.create_engine(postgres_url, settings, name)
    try:
        assert await served(engine)
        await ended(postgres_url, settings, name)
        assert await served(engine)
    finally:
        await engine.dispose()
    assert logged(caplog) == []


@pytest.mark.anyio
async def test_a_statement_whose_connection_is_lost_is_unreachable(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Its connection ended as the statement ran: DatabaseUnreachable, logged, and the pool
    opens another for what comes next."""
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            with pytest.raises(DatabaseUnreachable):
                await connection.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
        assert await served(engine)
    finally:
        await engine.dispose()
    [(level, message, _)] = logged(caplog)
    assert (level, message) == (logging.WARNING, NOT_SERVED)


@pytest.mark.anyio
async def test_a_transaction_left_waiting_loses_its_session_and_its_locks(
    postgres_url: str, make_settings: Callable[..., Any]
) -> None:
    """As one whose process froze, or whose host was lost, with the budget's lock: PostgreSQL
    gives the lock to the next, and the one that comes back finds its connection lost."""
    settings = make_settings().database
    short = settings.model_copy(update={"idle_in_transaction_timeout": 0.2})
    frozen = database.create_engine(postgres_url, short, "ai-cloud frozen")
    engine = database.create_engine(postgres_url, settings, "ai-cloud tests")
    lock = text("SELECT pg_advisory_xact_lock(20261231)")
    try:
        async with frozen.connect() as holder:
            await holder.execute(lock)
            async with asyncio.timeout(5), engine.begin() as other:
                await other.execute(lock)
            with pytest.raises(DatabaseUnreachable):
                await holder.execute(text("SELECT 1"))
    finally:
        await frozen.dispose()
        await engine.dispose()


@pytest.mark.anyio
async def test_a_statement_on_a_connection_that_the_driver_closed_is_unreachable(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A connection that the driver closed, as after its protocol failed: SQLAlchemy finds it
    lost, from an error with no SQLSTATE, and DatabaseUnreachable says so; the pool opens
    another for what comes next."""
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.close()
            with pytest.raises(DatabaseUnreachable) as raised:
                await connection.execute(text("SELECT 1"))
        assert getattr(raised.value.__cause__, "sqlstate", "none read") is None
        assert await served(engine)
    finally:
        await engine.dispose()
    [(level, message, _)] = logged(caplog)
    assert (level, message) == (logging.WARNING, NOT_SERVED)


@pytest.mark.anyio
async def test_a_statement_with_no_answer_within_its_timeout_is_unreachable(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """No answer within command_timeout: DatabaseUnreachable, from the driver's TimeoutError,
    which a caller's own deadline would otherwise read as its own, and the engine serves what
    comes next."""
    settings = make_settings(database={"command_timeout": 0.2}).database
    engine = database.create_engine(postgres_url, settings, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            with pytest.raises(DatabaseUnreachable) as raised:
                await connection.execute(text("SELECT pg_sleep(5)"))
        assert type(raised.value.__cause__) is TimeoutError
        assert await served(engine)
    finally:
        await engine.dispose()
    assert logged(caplog) == [(logging.WARNING, NOT_SERVED, "builtins.TimeoutError")]
    [warned] = carried(caplog)
    assert warned is raised.value.__cause__


@pytest.mark.anyio
async def test_a_deadline_that_passes_in_a_statement_stays_the_caller_s(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A caller's deadline, asyncio.timeout, cancels the statement that it waits for: its own
    TimeoutError, not DatabaseUnreachable, which the cancellation would make, since SQLAlchemy
    counts it as a lost connection."""
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            with pytest.raises(TimeoutError) as raised:
                async with asyncio.timeout(0.2):
                    await connection.execute(text("SELECT pg_sleep(5)"))
        assert isinstance(raised.value.__cause__, asyncio.CancelledError)
        assert await served(engine)
    finally:
        await engine.dispose()
    assert logged(caplog) == []


@pytest.mark.anyio
async def test_postgresql_that_refuses_a_connection_for_now_is_unreachable(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """PostgreSQL answers, and refuses the connection for now: too many connections, 53300, as
    for a role whose connections are all taken (PostgreSQL 18, miscinit.c,
    InitializeSessionUserId). DatabaseUnreachable, logged with the SQLSTATE alone."""
    settings = make_settings().database
    role, password = f"limited_{secrets.token_hex(4)}", secrets.token_hex(16)
    admin = database.create_engine(postgres_url, settings, "ai-cloud tests")
    url = make_url(postgres_url).set(username=role, password=password)
    engine = database.create_engine(url.render_as_string(hide_password=False), settings, role)
    try:
        async with admin.begin() as connection:
            await connection.execute(
                text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' CONNECTION LIMIT 0")
            )
        with pytest.raises(DatabaseUnreachable) as raised:
            async with engine.connect():
                pass
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
        await admin.dispose()
    assert getattr(raised.value.__cause__, "sqlstate", None) == "53300"
    assert logged(caplog) == [(logging.WARNING, NONE_HAD, "53300")]
    assert password not in caplog.text


def test_a_pool_warns_once_for_each_cause_while_none_opens(
    make_settings: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Causes that take turns, as the driver's connect_timeout and the pool's own timeout do
    while PostgreSQL answers nothing: a warning for each, not one at each turn, and one line
    once a connection is had (the review of #87;
    docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    failures: list[Exception] = [
        TimeoutError(),
        PoolTimeout("no connection free"),
        TimeoutError(),
        PoolTimeout("no connection free"),
    ]
    had: Any = object()

    def connect(_pool: AsyncAdaptedQueuePool) -> PoolProxiedConnection:
        if failures:
            raise failures.pop(0)
        return had

    monkeypatch.setattr(AsyncAdaptedQueuePool, "connect", connect)
    url = "postgresql://ai-cloud@127.0.0.1/ai-cloud"
    pool = database.create_engine(url, make_settings().database, "ai-cloud tests").sync_engine.pool
    for _ in range(4):
        with pytest.raises(DatabaseUnreachable):
            pool.connect()
    assert pool.connect() is had
    assert pool.connect() is had
    failures.append(TimeoutError())
    with pytest.raises(DatabaseUnreachable):
        pool.connect()
    assert logged(caplog) == [
        (logging.WARNING, NONE_HAD, "builtins.TimeoutError"),
        (logging.WARNING, NONE_HAD, "sqlalchemy.exc.TimeoutError"),
        (logging.INFO, HAD_AGAIN, None),
        (logging.WARNING, NONE_HAD, "builtins.TimeoutError"),
    ]


@pytest.mark.anyio
async def test_a_certificate_of_postgresql_s_that_does_not_verify_is_not_unreachable(
    make_settings: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """A server whose certificate another authority issued than the one that the cloud
    trusts, under verify-full: the deployment's error, which waiting does not mend, as a
    password refused is. ssl's own error, an OSError, which a 500 answers and the server logs,
    and no warning of an outage
    (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    certificate = tls.authority(tmp_path, "postgresql")
    trusted, _ = tls.authority(tmp_path, "trusted")
    # The authority that the cloud trusts, by libpq's variable, which asyncpg reads too.
    monkeypatch.setenv("PGSSLROOTCERT", str(trusted))
    settings = make_settings().database
    async with tls.serving(certificate, postgres=True) as port:
        url = f"postgresql://ai-cloud@{tls.LOOPBACK}:{port}/ai-cloud?ssl=verify-full"
        engine = database.create_engine(url, settings, "ai-cloud tests")
        try:
            with pytest.raises(ssl.SSLCertVerificationError):
                async with engine.connect():
                    pass
        finally:
            await engine.dispose()
    assert logged(caplog) == []


@pytest.mark.anyio
async def test_postgresql_that_refuses_the_cloud_s_password_is_not_unreachable(
    postgres_url: str, make_settings: Callable[..., Any], caplog: pytest.LogCaptureFixture
) -> None:
    """A password that PostgreSQL refuses, 28P01, is the deployment's error, which waiting
    does not mend: the driver's error, as before, which a 500 answers and the server logs."""
    url = make_url(postgres_url).set(password=secrets.token_hex(16))
    settings = make_settings().database
    refused = url.render_as_string(hide_password=False)
    engine = database.create_engine(refused, settings, "ai-cloud tests")
    try:
        with pytest.raises(DBAPIError) as raised:
            async with engine.connect():
                pass
    finally:
        await engine.dispose()
    assert getattr(raised.value.orig, "sqlstate", None) == "28P01"
    assert logged(caplog) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("state", "unreachable"),
    [
        ("08006", True),  # connection_failure
        ("53100", True),  # disk_full
        ("53300", True),  # too_many_connections
        ("25P03", True),  # idle_in_transaction_session_timeout
        ("57P01", True),  # admin_shutdown
        ("57P02", True),  # crash_shutdown
        ("57P03", True),  # cannot_connect_now
        ("25P02", False),  # in_failed_sql_transaction
        ("57014", False),  # query_canceled
        ("57P04", False),  # database_dropped
        ("40001", False),  # serialization_failure
        ("42501", False),  # insufficient_privilege
    ],
)
async def test_what_postgresql_says_of_a_statement_that_it_cannot_serve_is_unreachable(
    postgres_url: str,
    make_settings: Callable[..., Any],
    caplog: pytest.LogCaptureFixture,
    state: str,
    unreachable: bool,
) -> None:
    """By its SQLSTATE alone, on a connection that stays open: classes 08 and 53, and 57P01 to
    57P03, as HikariCP and Spring read them, and 25P03, which ends the session; any other stays
    the driver's error."""
    raising = f"DO $$ BEGIN RAISE EXCEPTION 'raised' USING ERRCODE = '{state}'; END $$"
    engine = database.create_engine(postgres_url, make_settings().database, "ai-cloud tests")
    try:
        async with engine.connect() as connection:
            with pytest.raises(DatabaseUnreachable if unreachable else DBAPIError) as raised:
                await connection.execute(text(raising))
    finally:
        await engine.dispose()
    original = raised.value.__cause__ if unreachable else raised.value.orig
    assert getattr(original, "sqlstate", None) == state
    assert logged(caplog) == ([(logging.WARNING, NOT_SERVED, state)] if unreachable else [])

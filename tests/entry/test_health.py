# SPDX-License-Identifier: MIT
"""``ai-cloud health api`` asks the api on its own machine for ``/health``, as one of the names
that the api serves, and fails with a message that names no value the api gave. ``ai-cloud
health worker`` reads how old the worker's heartbeat is, which the worker renews while it
runs. ``ai-cloud health agent`` asks the agent, for which LiveKit Agents answers, and tells
what the models took of the day's budget
(docs/decisions/0034-metering-and-the-daily-budget.md)."""

import asyncio
import errno
import logging
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from conversation_rows import zone_of_another_day
from events_module import until

from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.api import GEMINI_API_KEY_ENV
from ai_cloud.conversation.domain.budget import Kind, Line
from ai_cloud.conversation.service.metering import budget_of, now
from ai_cloud.entry import health
from ai_cloud.entry.health import HEARTBEAT_NAME, Heartbeat, Unhealthy
from ai_cloud.shared.database import DATABASE_URL_ENV, create_engine

# Production's three names, each its own, as a deployment's local.toml gives them.
NAMES = {
    "accounts": {"join": {"address": "https://cloud.example"}},
    "app_api": {"address": "https://api.cloud.example"},
    "devices": {"server": "https://device.cloud.example"},
}


class _Api(BaseHTTPRequestHandler):
    status = 200
    asked: list[tuple[str, str | None]]

    def do_GET(self) -> None:
        self.asked.append((self.path, self.headers.get("Host")))
        self.send_response(self.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def api() -> Iterator[Callable[[int], tuple[int, list[tuple[str, str | None]]]]]:
    """Serves on the loopback, answering each request with the status given; returns its
    port, and the path and ``Host`` of each request."""
    servers: list[ThreadingHTTPServer] = []

    def serve(status: int) -> tuple[int, list[tuple[str, str | None]]]:
        asked: list[tuple[str, str | None]] = []
        handler = type("Handler", (_Api,), {"status": status, "asked": asked})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], asked

    yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def raw() -> Iterator[Callable[[bytes | None], int]]:
    """Listens on the loopback, and answers each connection with the bytes given once its
    request came, or with nothing, keeping it open; returns the port."""
    listeners: list[socket.socket] = []
    taken: list[socket.socket] = []

    def listen(reply: bytes | None) -> int:
        listener = socket.create_server(("127.0.0.1", 0))
        listeners.append(listener)

        def take() -> None:
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                taken.append(connection)
                connection.recv(65536)
                if reply is not None:
                    connection.sendall(reply)
                    connection.close()

        threading.Thread(target=take, daemon=True).start()
        return listener.getsockname()[1]

    yield listen
    for each in [*taken, *listeners]:
        each.close()


def test_it_asks_for_health_as_a_name_the_api_serves(api: Any, make_settings: Any) -> None:
    port, asked = api(200)
    health.check_api(make_settings(api={"host": "0.0.0.0", "port": port}, **NAMES))
    # The public pages' name, the first of the three, rather than the address it reaches.
    assert asked == [("/health", "cloud.example")]


def test_a_name_that_is_an_ipv6_address_goes_in_brackets(api: Any, make_settings: Any) -> None:
    port, asked = api(200)
    every = "http://[::1]:8000"
    names = {"accounts": {"join": {"address": every}}, "app_api": {"address": every}}
    health.check_api(make_settings(api={"port": port}, devices={"server": every}, **names))
    assert asked == [("/health", "[::1]")]


@pytest.mark.parametrize("status", [301, 400, 404, 500, 503])
def test_any_other_answer_fails_it(api: Any, make_settings: Any, status: int) -> None:
    port, _ = api(status)
    with pytest.raises(Unhealthy, match=f"^the api answered {status}$"):
        health.check_api(make_settings(api={"port": port}, **NAMES))


def test_an_api_that_is_not_there_fails_it(make_settings: Any) -> None:
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    # The system's own words for it, which differ from one system to another.
    with pytest.raises(OSError) as refused:
        socket.create_connection(("127.0.0.1", port), timeout=5)
    assert refused.value.strerror
    with pytest.raises(Unhealthy) as error:
        health.check_api(make_settings(api={"port": port}, **NAMES))
    assert str(error.value) == f"the api does not answer: {refused.value.strerror}"


def test_an_api_that_says_nothing_fails_it_in_time(raw: Any, make_settings: Any) -> None:
    settings = make_settings(api={"port": raw(None), "health_timeout": 0.2}, **NAMES)
    failed: list[Exception] = []

    def check() -> None:
        try:
            health.check_api(settings)
        except Exception as error:
            failed.append(error)

    # Bounded here, so that a check that would wait without end fails instead of hanging.
    checking = threading.Thread(target=check, daemon=True)
    checking.start()
    checking.join(timeout=10)
    assert not checking.is_alive()
    assert [(type(error), str(error)) for error in failed] == [
        (Unhealthy, "the api does not answer: TimeoutError")
    ]


def test_an_answer_that_is_not_http_fails_it(raw: Any, make_settings: Any) -> None:
    port = raw(b"nothing like HTTP\r\n\r\n")
    with pytest.raises(Unhealthy, match=r"^the api's answer is not HTTP$"):
        health.check_api(make_settings(api={"port": port}, **NAMES))


@pytest.mark.parametrize(
    ("listening", "reached"),
    [
        ("0.0.0.0", "127.0.0.1"),
        ("::", "::1"),
        ("127.0.0.1", "127.0.0.1"),
        ("10.1.2.3", "10.1.2.3"),
        ("::1", "::1"),
        ("localhost", "localhost"),
    ],
)
def test_it_reaches_the_api_where_it_listens(listening: str, reached: str) -> None:
    assert health._reachable(listening) == reached


# The worker's.


class _Unreadable(Path):
    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        raise PermissionError(errno.EACCES, "Permission denied")


def test_a_heartbeat_younger_than_its_timeout_passes(tmp_path: Path, make_settings: Any) -> None:
    beat = tmp_path / "beat"
    beat.touch()
    renewed = beat.stat().st_mtime
    settings = make_settings(worker={"heartbeat_timeout": 30})
    health.check_worker(settings, beat, clock=lambda: renewed + 30)
    with pytest.raises(Unhealthy, match=r"^the worker's heartbeat is 31 s old$"):
        health.check_worker(settings, beat, clock=lambda: renewed + 30.6)


def test_a_worker_without_a_heartbeat_fails_it(tmp_path: Path, make_settings: Any) -> None:
    with pytest.raises(Unhealthy, match=r"^the worker has no heartbeat$"):
        health.check_worker(make_settings(), tmp_path / "beat")


def test_a_heartbeat_that_cannot_be_read_fails_it(tmp_path: Path, make_settings: Any) -> None:
    with pytest.raises(
        Unhealthy, match=r"^the worker's heartbeat cannot be read: Permission denied$"
    ):
        health.check_worker(make_settings(), _Unreadable(tmp_path / "beat"))


def test_the_heartbeat_is_in_the_temporary_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_settings: Any
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert health.heartbeat_path() == tmp_path / HEARTBEAT_NAME
    Heartbeat(health.heartbeat_path(), 30).beat()
    health.check_worker(make_settings())


# The agent's.


def test_an_agent_that_answers_passes(api: Any, make_settings: Any) -> None:
    port, asked = api(200)
    health.check_agent(make_settings(agent={"host": "0.0.0.0", "port": port}))
    assert asked == [("/", f"127.0.0.1:{port}")]


@pytest.mark.parametrize(("key", "engine"), [("", "gemini"), ("hunter2", "echo")])
def test_an_agent_without_a_model_passes_and_says_so(
    api: Any, make_settings: Any, monkeypatch: pytest.MonkeyPatch, key: str, engine: str
) -> None:
    monkeypatch.setenv(GEMINI_API_KEY_ENV, key)
    port, _ = api(200)
    settings = make_settings(agent={"port": port}, conversation={"engine": engine})
    remark = health.check_agent(settings)
    assert remark.startswith("no model is configured (AI_CLOUD_GEMINI_API_KEY): ")
    assert "hunter2" not in remark


@pytest.mark.anyio
async def test_an_agent_with_a_model_says_what_the_day_took_and_has_left(
    api: Any, make_settings: Any, monkeypatch: pytest.MonkeyPatch, database: str
) -> None:
    """The operator reads it in the container's state (docker inspect): the day, in its zone,
    what is spent of what it may take, and each model's units by kind, those that were estimated
    apart. Of today alone."""
    monkeypatch.setenv(GEMINI_API_KEY_ENV, "hunter2")
    monkeypatch.setenv(DATABASE_URL_ENV, database)
    port, _ = api(200)
    zone = zone_of_another_day()
    settings = make_settings(
        agent={"port": port}, conversation={"budget": {"daily": 2, "hold": 0.1, "zone": zone}}
    )
    today = budget_of(settings.conversation).day(now())
    day = f"the day of {today.isoformat()}, {zone}"
    remark = await asyncio.to_thread(health.check_agent, settings)
    assert remark == f"{day}: $0.0000 of $2.0000, $2.0000 left; no model was used"
    engine = create_engine(database, settings.database, "ai-cloud tests")
    try:
        async with PostgresStore(engine).transaction() as store:
            await store.record(
                today,
                [
                    Line("google", "gemini-4-live", Kind.OUTPUT_AUDIO, 40, Decimal("0.00048")),
                    Line("google", "gemini-4-live", Kind.INPUT_AUDIO, 1000, Decimal("0.4")),
                    Line("google", "gemini-4-live", Kind.INPUT_AUDIO, 200, Decimal("0.1"), True),
                ],
            )
            yesterday = today - timedelta(days=1)
            await store.record(yesterday, [Line("google", "old", Kind.INPUT_TEXT, 7, Decimal(1))])
    finally:
        await engine.dispose()
    remark = await asyncio.to_thread(health.check_agent, settings)
    assert remark == (
        f"{day}: $0.5005 of $2.0000, $1.4995 left; gemini-4-live input_audio_tokens 1000, "
        "gemini-4-live input_audio_tokens 200 estimated, gemini-4-live output_audio_tokens 40"
    )


def test_an_agent_passes_though_the_day_s_use_cannot_be_read(
    api: Any, raw: Any, make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent works, and PostgreSQL has its own check: this one says what failed, in its
    time, and nothing of the database's address."""
    monkeypatch.setenv(GEMINI_API_KEY_ENV, "hunter2")
    port, _ = api(200)
    settings = make_settings(agent={"port": port, "health_timeout": 0.5})
    unread = "the day's use of the models cannot be read: "
    assert health.check_agent(settings) == f"{unread}ConfigError"
    silent = f"postgresql://ai_cloud:hunter2@127.0.0.1:{raw(None)}/ai_cloud"
    monkeypatch.setenv(DATABASE_URL_ENV, silent)
    asked = time.monotonic()
    assert health.check_agent(settings) == f"{unread}TimeoutError"
    assert time.monotonic() - asked < 2


def test_an_agent_that_livekit_has_not_registered_fails_it(api: Any, make_settings: Any) -> None:
    port, _ = api(503)
    with pytest.raises(Unhealthy, match=r"^the agent answered 503$"):
        health.check_agent(make_settings(agent={"port": port}))


def test_an_agent_that_says_nothing_fails_it_in_time(raw: Any, make_settings: Any) -> None:
    settings = make_settings(agent={"port": raw(None), "health_timeout": 0.2})
    with pytest.raises(Unhealthy, match=r"^the agent does not answer: TimeoutError$"):
        health.check_agent(settings)


def test_each_role_has_its_check() -> None:
    assert dict(health.CHECKS) == {
        "api": health.check_api,
        "worker": health.check_worker,
        "agent": health.check_agent,
    }


@pytest.mark.anyio
async def test_the_heartbeat_is_renewed_every_half_of_its_timeout(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    beats = Heartbeat(beat, 2)
    beats.beat()
    os.utime(beat, (0, 0))
    stop = asyncio.Event()
    started = time.monotonic()
    running = asyncio.create_task(beats.run(stop))

    async def renewed() -> bool:
        return beat.stat().st_mtime > 0

    await until(renewed)
    # After half of the timeout, not at once nor after all of it.
    assert 1 <= time.monotonic() - started < 1.9
    stop.set()
    await asyncio.wait_for(running, 5)
    # A worker that stops is not healthy.
    assert not beat.exists()


@pytest.mark.anyio
async def test_a_renewal_that_fails_is_logged_and_the_next_tried(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    beat = tmp_path / "gone" / "beat"
    stop = asyncio.Event()
    running = asyncio.create_task(Heartbeat(beat, 0.1).run(stop))

    async def failed() -> bool:
        return any(
            r.getMessage() == "the worker's heartbeat cannot be written" for r in caplog.records
        )

    with caplog.at_level(logging.ERROR, logger=health.__name__):
        await until(failed)
    [record, *_] = [r for r in caplog.records if r.name == health.__name__]
    assert record.levelno == logging.ERROR
    assert record.reason == os.strerror(errno.ENOENT)
    beat.parent.mkdir()

    async def renewed() -> bool:
        return beat.exists()

    await until(renewed)
    stop.set()
    await asyncio.wait_for(running, 5)
    assert not beat.exists()


@pytest.mark.anyio
async def test_a_heartbeat_that_cannot_be_removed_lets_the_worker_stop(tmp_path: Path) -> None:
    # A directory, which unlink does not remove.
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(Heartbeat(tmp_path, 30).run(stop), 5)
    assert tmp_path.is_dir()

# SPDX-License-Identifier: MIT
"""``ai-cloud health`` asks the api on its own machine for ``/health``, as one of the names
that the api serves, and fails with a message that names no value the api gave."""

import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from ai_cloud.entry import health
from ai_cloud.entry.health import Unhealthy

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
    health.check(make_settings(api={"host": "0.0.0.0", "port": port}, **NAMES))
    # The public pages' name, the first of the three, rather than the address it reaches.
    assert asked == [("/health", "cloud.example")]


def test_a_name_that_is_an_ipv6_address_goes_in_brackets(api: Any, make_settings: Any) -> None:
    port, asked = api(200)
    every = "http://[::1]:8000"
    names = {"accounts": {"join": {"address": every}}, "app_api": {"address": every}}
    health.check(make_settings(api={"port": port}, devices={"server": every}, **names))
    assert asked == [("/health", "[::1]")]


@pytest.mark.parametrize("status", [301, 400, 404, 500, 503])
def test_any_other_answer_fails_it(api: Any, make_settings: Any, status: int) -> None:
    port, _ = api(status)
    with pytest.raises(Unhealthy, match=f"^the api answered {status}$"):
        health.check(make_settings(api={"port": port}, **NAMES))


def test_an_api_that_is_not_there_fails_it(make_settings: Any) -> None:
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    # The system's own words for it, which differ from one system to another.
    with pytest.raises(OSError) as refused:
        socket.create_connection(("127.0.0.1", port), timeout=5)
    assert refused.value.strerror
    with pytest.raises(Unhealthy) as error:
        health.check(make_settings(api={"port": port}, **NAMES))
    assert str(error.value) == f"the api does not answer: {refused.value.strerror}"


def test_an_api_that_says_nothing_fails_it_in_time(raw: Any, make_settings: Any) -> None:
    settings = make_settings(api={"port": raw(None), "health_timeout": 0.2}, **NAMES)
    failed: list[Exception] = []

    def check() -> None:
        try:
            health.check(settings)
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
        health.check(make_settings(api={"port": port}, **NAMES))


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

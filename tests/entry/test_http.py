# SPDX-License-Identifier: MIT
"""What a request's head may hold, and how the api refuses one that holds more
(docs/decisions/0019-what-a-request-may-bring.md): each limit at its edge, as the configuration
sets it, through the protocol that the api's server runs, on a transport of the tests' own;
and once through the server itself."""

import asyncio
import json
import logging
import re
from collections.abc import Callable, Iterator
from http import HTTPStatus
from importlib.metadata import version
from typing import Any

import pytest
import uvicorn
from uvicorn.server import ServerState

from ai_cloud.entry.api import server_config
from ai_cloud.entry.http import HttpProtocol
from ai_cloud.shared.config import load_config

pytestmark = pytest.mark.anyio

WAIT = 5.0  # seconds a test waits for what should come at once
API = load_config("development")["api"]
TARGET = API["max_request_target"]
HEAD = API["max_request_head"]
FIELDS = API["max_request_fields"]
HOST = b"Host: cloud.test\r\n"
# Bytes of each field that pads a head: under the 8,192 of a line that websockets takes in a
# handshake (websockets 17.3, http11.py).
PAD = 4000
WEBSOCKET = (
    b"Upgrade: websocket",
    b"Connection: Upgrade",
    b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
    b"Sec-WebSocket-Version: 13",
)


def padded(size: int, *fields: bytes, method: bytes = b"GET", target: bytes = b"/") -> bytes:
    """A request's head of ``size`` bytes, with Host and ``fields``, padded with fields of
    ``PAD`` bytes at most."""
    head = b"%s %s HTTP/1.1\r\n" % (method, target) + HOST
    head += b"".join(field + b"\r\n" for field in fields)
    room = size - len(head) - len(b"\r\n")
    count = -(-room // PAD)
    lines = [room // count + (each < room % count) for each in range(count)]
    padding = b"".join(b"X-Pad: " + b"a" * (line - len(b"X-Pad: \r\n")) + b"\r\n" for line in lines)
    assert min(lines) >= len(b"X-Pad: \r\n")
    result = head + padding + b"\r\n"
    assert len(result) == size
    return result


# A request with a chunked body, and its fields: Host, Transfer-Encoding and one pad.
CHUNKED = padded(500, b"Transfer-Encoding: chunked", method=b"POST", target=b"/post")
CHUNKED_FIELDS = 3
# A chunked body, which holds "hello".
BODY = b"5\r\nhello\r\n0\r\n\r\n"


def trailers(count: int) -> bytes:
    return b"".join(b"X-Trailer-%d: 1\r\n" % each for each in range(count))


def trailer_section(size: int) -> bytes:
    """What follows a chunk's content, of ``size`` bytes: its line's end, the last chunk, and a
    trailer section of one field."""
    start, end = b"\r\n0\r\nX-Trailer: ", b"\r\n\r\n"
    return start + b"a" * (size - len(start) - len(end)) + end


class Transport:
    """What the protocol asks of its transport: what it wrote, whether it reads, how often it
    closed it or cut it, and the protocol that it handed the connection to."""

    def __init__(self) -> None:
        self.written = bytearray()
        self.reading = True
        self.closed = 0
        self.aborted = 0
        self.protocol: Any = None

    def get_extra_info(self, name: str, default: object = None) -> object:
        return default

    def write(self, data: bytes) -> None:
        self.written += data

    def is_closing(self) -> bool:
        return self.closed > 0

    def pause_reading(self) -> None:
        self.reading = False

    def resume_reading(self) -> None:
        self.reading = True

    def close(self) -> None:
        self.closed += 1

    def abort(self) -> None:
        self.aborted += 1

    def set_protocol(self, protocol: object) -> None:
        self.protocol = protocol


class Application:
    """Answers each request with 200 once let, having read its body unless told not to, and
    keeps what it saw of each: its path, its fields, trailers included, and its body; and how
    many it heard go away. Accepts a WebSocket, and keeps it until it goes away."""

    def __init__(self, *, reads: bool = True) -> None:
        self.reads = reads
        self.seen: list[tuple[bytes, int, bytes]] = []
        self.disconnected = 0
        self.go = asyncio.Event()
        self.go.set()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await receive()
            return
        body = b""
        while self.reads:
            message = await receive()
            if message["type"] == "http.disconnect":
                self.disconnected += 1
                return
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        self.seen.append((scope["raw_path"], len(scope["headers"]), body))
        await self.go.wait()
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]}
        )
        await send({"type": "http.response.body", "body": b"ok"})


def connected(make_settings: Any, app: Application, transport: Transport, **api: Any) -> Any:
    """The protocol that the api's server runs, as ``server_config`` has uvicorn make it,
    connected through ``transport``."""
    config = server_config(app, make_settings(api=api))  # type: ignore[arg-type]
    config.load()
    protocol = config.http_protocol_class(config=config, server_state=ServerState(), app_state={})
    assert isinstance(protocol, HttpProtocol)
    protocol.connection_made(transport)  # type: ignore[arg-type]
    return protocol


def statuses(transport: Transport) -> list[int]:
    return [int(code) for code in re.findall(rb"HTTP/1\.1 (\d{3}) ", transport.written)]


async def settled() -> None:
    """Lets what the protocol started run as far as it goes."""
    for _ in range(50):
        await asyncio.sleep(0)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(WAIT):
        while not condition():
            await asyncio.sleep(0)
    await settled()


async def answered(transport: Transport, count: int) -> list[int]:
    """The statuses written, once there are at least ``count``."""
    await until(lambda: len(statuses(transport)) >= count)
    return statuses(transport)


def assert_refused(transport: Transport, status: int, detail: str) -> None:
    """The last answer written refuses the request as a problem, and the connection closed."""
    written = bytes(transport.written)
    head, _, body = written[written.rindex(b"HTTP/1.1 ") :].partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 %d " % status)
    fields = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:])
    assert fields[b"content-type"] == b"application/problem+json"
    assert fields[b"connection"] == b"close"
    assert fields[b"content-length"] == b"%d" % len(body)
    assert json.loads(body) == {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "detail": detail,
    }
    assert transport.closed
    assert not transport.reading


@pytest.fixture
def logged() -> Iterator[list[logging.LogRecord]]:
    """The records that uvicorn's error logger writes, at WARNING and above."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = records.append  # type: ignore[method-assign]
    logger = logging.getLogger("uvicorn.error")
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


def test_the_limits_hold_a_request_line_as_rfc_9112_asks() -> None:
    # "It is RECOMMENDED that all HTTP senders and recipients support, at a minimum,
    # request-line lengths of 8000 octets" (RFC 9112, 3).
    assert TARGET >= 8000
    assert len(b"OPTIONS ") + TARGET + len(b" HTTP/1.1\r\n") + len(HOST + b"\r\n") < HEAD


@pytest.mark.parametrize("read", [None, 100])
@pytest.mark.parametrize("over", [0, 1])
async def test_a_target_of_the_limit_is_served_and_a_longer_one_refused(
    make_settings: Any, read: int | None, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    target = b"/" + b"a" * (TARGET - 1 + over)
    request = b"GET " + target + b" HTTP/1.1\r\n" + HOST + b"\r\n"
    for start in range(0, len(request), read or len(request)):
        protocol.data_received(request[start : start + (read or len(request))])
    if over:
        assert await answered(transport, 1) == [414]
        assert_refused(transport, 414, f"a request's target has {TARGET} bytes at most")
        assert app.seen == []
    else:
        assert await answered(transport, 1) == [200]
        assert app.seen == [(target, 1, b"")]
        assert not transport.closed


@pytest.mark.parametrize("read", [None, 1000, 1])
@pytest.mark.parametrize("over", [0, 1])
async def test_a_head_of_the_limit_is_served_and_a_longer_one_refused(
    make_settings: Any, read: int | None, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    request = padded(HEAD + over)
    for start in range(0, len(request), read or len(request)):
        protocol.data_received(request[start : start + (read or len(request))])
    if over:
        assert await answered(transport, 1) == [431]
        assert_refused(transport, 431, f"a request's head has {HEAD} bytes at most")
        assert app.seen == []
    else:
        assert await answered(transport, 1) == [200]
        assert len(app.seen) == 1
        assert not transport.closed


@pytest.mark.parametrize("over", [0, 1])
async def test_each_head_of_a_pipeline_is_counted_from_its_own_start(
    make_settings: Any, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(padded(HEAD, target=b"/first") + padded(HEAD + over, target=b"/second"))
    if over:
        # Answered after the request before it, as answers go in order (RFC 9112, 9.3.2).
        assert await answered(transport, 2) == [200, 431]
        assert_refused(transport, 431, f"a request's head has {HEAD} bytes at most")
        assert [path for path, *_ in app.seen] == [b"/first"]
    else:
        assert await answered(transport, 2) == [200, 200]
        assert [path for path, *_ in app.seen] == [b"/first", b"/second"]


@pytest.mark.parametrize("held_back", [1, 2, 3])
@pytest.mark.parametrize("over", [0, 1])
async def test_a_blank_line_that_two_reads_part_ends_its_head(
    make_settings: Any, held_back: int, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    first, second = padded(1000, target=b"/first"), padded(HEAD + over, target=b"/second")
    protocol.data_received(first[:-held_back])
    protocol.data_received(first[-held_back:] + second)
    assert await answered(transport, 2) == [200, 431 if over else 200]


@pytest.mark.parametrize("over", [0, 1])
async def test_a_head_after_a_body_of_declared_length_is_counted_from_the_body_s_end(
    make_settings: Any, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    body = b"x" * (HEAD + 3000)
    post = padded(500, b"Content-Length: %d" % len(body), method=b"POST", target=b"/post")
    following = padded(1000, target=b"/a") + padded(HEAD + over, target=b"/b")
    protocol.data_received(post + body + following)
    assert await answered(transport, 3) == [200, 200, 431 if over else 200]
    assert app.seen[0] == (b"/post", 3, body)


@pytest.mark.parametrize("over", [0, 1])
async def test_a_head_after_a_chunked_body_is_counted_from_the_body_s_end(
    make_settings: Any, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(CHUNKED + BODY)
    assert await answered(transport, 1) == [200]
    # With no answer owed before it: a refusal is answered at once.
    protocol.data_received(padded(HEAD + over, target=b"/next"))
    assert await answered(transport, 2) == [200, 431 if over else 200]
    assert app.seen[0] == (b"/post", CHUNKED_FIELDS, b"hello")


@pytest.mark.parametrize("with_head", [1, 2, 3, len(BODY)])
@pytest.mark.parametrize("over", [0, 1])
async def test_a_head_that_begins_where_a_chunked_body_ends_is_counted_from_its_start(
    make_settings: Any, with_head: int, over: int
) -> None:
    """The head begins in the read that ends the body, with the body's last ``with_head``
    bytes, a blank line that two reads part among them, and goes on in the next read."""
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    following = padded(HEAD + over, target=b"/next")
    protocol.data_received(CHUNKED + BODY[:-with_head])
    protocol.data_received(BODY[-with_head:] + following[:1000])
    protocol.data_received(following[1000:])
    assert await answered(transport, 2) == [200, 431 if over else 200]


async def test_heads_that_come_with_a_chunked_body_s_end_are_counted_each_from_its_start(
    make_settings: Any,
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(
        CHUNKED + BODY + padded(10_000, target=b"/a") + padded(7_000, target=b"/b")
    )
    assert await answered(transport, 3) == [200, 200, 200]
    assert [path for path, *_ in app.seen] == [b"/post", b"/a", b"/b"]


async def test_a_body_of_declared_length_after_a_chunked_body_s_end_is_not_counted(
    make_settings: Any,
) -> None:
    """Its head ends where the piece that the room left does, after the chunked body's end."""
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    # Of a piece that holds content, all else counts: the chunk's two lines here.
    first = b"5\r\nhello\r\n"
    protocol.data_received(CHUNKED + first)
    end = b"0\r\n\r\n"
    size = HEAD - (len(first) - len(b"hello")) - len(end)
    protocol.data_received(
        end + padded(size, b"Content-Length: 3", method=b"POST", target=b"/next") + b"abc"
    )
    assert await answered(transport, 2) == [200, 200]
    assert [(path, body) for path, _, body in app.seen] == [
        (b"/post", b"hello"),
        (b"/next", b"abc"),
    ]


@pytest.mark.parametrize("over", [0, 1])
async def test_a_chunked_body_that_begins_where_another_ends_counts_its_chunk_s_line_end(
    make_settings: Any, over: int
) -> None:
    """Its chunk's content is a line's end, which with the chunk's own makes the read's last
    blank line: the chunk's own counts with the trailer section after it."""
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    second = padded(500, b"Transfer-Encoding: chunked", method=b"POST", target=b"/second")
    section = trailer_section(HEAD + over)
    protocol.data_received(CHUNKED + BODY + second + b"2\r\n\r\n" + section[:2])
    assert await answered(transport, 1) == [200]
    protocol.data_received(section[2:])
    if over:
        assert await answered(transport, 2) == [200, 431]
        assert_refused(
            transport,
            431,
            f"a request's trailer section, with the chunk framing before it, has {HEAD} bytes "
            "at most",
        )
    else:
        assert await answered(transport, 2) == [200, 200]
        assert app.seen[1] == (b"/second", CHUNKED_FIELDS + 1, b"\r\n")


async def test_a_chunked_body_holds_more_than_a_head(make_settings: Any) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    chunk = b"x" * HEAD
    body = b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for _ in range(3)) + b"0\r\n\r\n"
    protocol.data_received(CHUNKED + body)
    assert await answered(transport, 1) == [200]
    assert app.seen == [(b"/post", CHUNKED_FIELDS, chunk * 3)]


@pytest.mark.parametrize("over", [0, 1])
async def test_fields_of_the_limit_are_served_and_more_refused(
    make_settings: Any, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    fields = b"".join(b"X-Field-%d: 1\r\n" % each for each in range(FIELDS - 1 + over))
    protocol.data_received(b"GET / HTTP/1.1\r\n" + HOST + fields + b"\r\n")
    if over:
        assert await answered(transport, 1) == [431]
        assert_refused(transport, 431, f"a request has {FIELDS} header and trailer fields at most")
    else:
        assert await answered(transport, 1) == [200]
        assert app.seen == [(b"/", FIELDS, b"")]


@pytest.mark.parametrize("over", [0, 1])
async def test_trailer_fields_count_with_the_header_s(make_settings: Any, over: int) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(CHUNKED + b"5\r\nhello\r\n")
    # The application waits for the rest of the body.
    await settled()
    protocol.data_received(b"0\r\n" + trailers(FIELDS - CHUNKED_FIELDS + over) + b"\r\n")
    if over:
        assert await answered(transport, 1) == [431]
        assert_refused(transport, 431, f"a request has {FIELDS} header and trailer fields at most")
        # It hears no more of the request, as of one whose peer went away.
        await until(lambda: app.disconnected == 1)
        assert app.seen == []
    else:
        assert await answered(transport, 1) == [200]
        assert app.seen == [(b"/post", FIELDS, b"hello")]


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("over", [0, 1])
async def test_a_trailer_section_of_the_limit_is_served_and_a_longer_one_refused(
    make_settings: Any, split: bool, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    for read in (CHUNKED, b"5\r\n", b"hello"):
        protocol.data_received(read)
    section = trailer_section(HEAD + over)
    for read in (section[:1000], section[1000:]) if split else (section,):
        protocol.data_received(read)
    if over:
        assert await answered(transport, 1) == [431]
        assert_refused(
            transport,
            431,
            f"a request's trailer section, with the chunk framing before it, has {HEAD} bytes "
            "at most",
        )
        await until(lambda: app.disconnected == 1)
    else:
        assert await answered(transport, 1) == [200]
        assert app.seen == [(b"/post", CHUNKED_FIELDS + 1, b"hello")]


async def test_a_refused_request_is_answered_after_those_before_it(make_settings: Any) -> None:
    transport, app = Transport(), Application()
    app.go.clear()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(
        padded(1000, target=b"/1") + padded(1000, target=b"/2") + padded(HEAD + 1, target=b"/3")
    )
    await settled()
    # Nothing is written while an answer before it is owed, nor read.
    assert statuses(transport) == []
    assert not transport.closed
    assert not transport.reading
    app.go.set()
    assert await answered(transport, 3) == [200, 200, 431]
    assert_refused(transport, 431, f"a request's head has {HEAD} bytes at most")
    assert [path for path, *_ in app.seen] == [b"/1", b"/2"]
    # As uvicorn counts the responses that it completes.
    assert protocol.server_state.total_requests == 2


async def test_a_refused_request_is_not_answered_once_the_server_stops(
    make_settings: Any,
) -> None:
    transport, app = Transport(), Application()
    app.go.clear()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(padded(1000, target=b"/1") + padded(HEAD + 1, target=b"/2"))
    await settled()
    # As the server shuts down: the request before it is answered, with connection: close
    # (uvicorn 0.58, httptools_impl.py).
    protocol.shutdown()
    app.go.set()
    assert await answered(transport, 1) == [200]
    assert b"\r\nconnection: close\r\n" in transport.written
    assert transport.closed == 1


async def test_a_body_refused_as_it_waits_its_turn_is_answered_in_it(make_settings: Any) -> None:
    transport, app = Transport(), Application()
    app.go.clear()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(padded(1000, target=b"/1"))
    await settled()
    too_many = trailers(FIELDS - CHUNKED_FIELDS + 1)
    protocol.data_received(CHUNKED + b"5\r\nhello\r\n0\r\n" + too_many + b"\r\n")
    await settled()
    assert statuses(transport) == []
    app.go.set()
    assert await answered(transport, 2) == [200, 431]
    assert_refused(transport, 431, f"a request has {FIELDS} header and trailer fields at most")
    # The refused request never reached the application.
    assert [path for path, *_ in app.seen] == [b"/1"]
    assert app.disconnected == 0


async def test_a_body_refused_once_its_request_was_answered_closes_the_connection(
    make_settings: Any,
) -> None:
    transport, app = Transport(), Application(reads=False)
    protocol = connected(make_settings, app, transport)
    protocol.data_received(CHUNKED + b"5\r\nhello\r\n")
    assert await answered(transport, 1) == [200]
    protocol.data_received(b"0\r\n" + trailers(FIELDS) + b"\r\n")
    await settled()
    # No second answer to the same request.
    assert statuses(transport) == [200]
    assert transport.closed == 1


async def test_what_comes_after_a_refusal_is_not_read(make_settings: Any) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(padded(HEAD + 1))
    protocol.data_received(padded(1000))
    assert await answered(transport, 1) == [431]
    assert transport.closed == 1
    assert not transport.reading
    assert app.seen == []


@pytest.mark.parametrize("over", [0, 1])
async def test_a_handshake_is_upgraded_within_the_limit_and_refused_past_it(
    make_settings: Any, over: int
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.data_received(padded(HEAD + over, *WEBSOCKET, target=b"/link"))
    if over:
        assert await answered(transport, 1) == [431]
        assert transport.protocol is None
    else:
        assert await answered(transport, 1) == [101]
        assert transport.protocol is not None
        transport.protocol.connection_lost(None)
        await settled()


async def test_a_request_to_upgrade_to_what_is_not_served_is_served_as_it_came(
    make_settings: Any,
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    first = padded(HEAD - 100, b"Connection: Upgrade", b"Upgrade: h2c", target=b"/first")
    protocol.data_received(first[:-1])
    # What came after it in the same read is dropped, as uvicorn drops it (uvicorn 0.58,
    # httptools_impl.py).
    protocol.data_received(first[-1:] + padded(1000, target=b"/dropped"))
    protocol.data_received(padded(HEAD, target=b"/second"))
    assert await answered(transport, 2) == [200, 200]
    assert [path for path, *_ in app.seen] == [b"/first", b"/second"]


async def test_a_request_that_comes_keeps_its_connection_alive(make_settings: Any) -> None:
    """uvicorn closes a connection idle past its keep-alive (its httptools_impl.py), and the
    protocol, which reads what comes in its own way, still tells it that some came."""
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport)
    protocol.timeout_keep_alive = 0.5
    protocol.data_received(padded(1000, target=b"/1"))
    assert await answered(transport, 1) == [200]
    second = padded(1000, target=b"/2")
    protocol.data_received(second[:500])
    await asyncio.sleep(1)
    assert not transport.closed
    protocol.data_received(second[500:])
    assert await answered(transport, 2) == [200, 200]


async def test_a_request_that_cannot_be_parsed_is_answered_400_as_uvicorn_does(
    make_settings: Any, logged: list[logging.LogRecord]
) -> None:
    transport, app = Transport(), Application()
    protocol = connected(make_settings, app, transport, access_log=True)
    protocol.data_received(b"NOT HTTP\r\n\r\n" + padded(1000))
    assert await answered(transport, 1) == [400]
    assert transport.written.endswith(b"\r\n\r\nInvalid HTTP request received.")
    assert transport.closed == 1
    assert [record.getMessage() for record in logged] == ["Invalid HTTP request received."]


@pytest.mark.parametrize("access_log", [False, True])
async def test_a_refusal_is_logged_with_no_value_as_the_access_log_says(
    make_settings: Any, logged: list[logging.LogRecord], access_log: bool
) -> None:
    requests = [
        b"GET /" + b"a" * TARGET + b" HTTP/1.1\r\n" + HOST + b"\r\n",
        padded(HEAD + 1),
        b"GET / HTTP/1.1\r\n" + HOST + trailers(FIELDS) + b"\r\n",
        CHUNKED + b"5\r\n",
    ]
    for request in requests:
        transport = Transport()
        protocol = connected(make_settings, Application(), transport, access_log=access_log)
        protocol.data_received(request)
        if request.startswith(CHUNKED):
            protocol.data_received(b"hello" + trailer_section(HEAD + 1))
        assert await answered(transport, 1) == [431 if request != requests[0] else 414]
    lines = [
        "Request target too long.",
        "Request head too large.",
        "Too many request fields.",
        "Request trailer section too large.",
    ]
    assert [record.getMessage() for record in logged] == (lines if access_log else [])
    assert all(record.levelno == logging.WARNING and not record.args for record in logged)
    assert not any(record.exc_info for record in logged)


async def test_the_api_s_server_runs_the_protocol(make_settings: Any) -> None:
    app = Application()
    config = server_config(app, make_settings(), host="127.0.0.1", port=0, lifespan="off")  # type: ignore[arg-type]
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(WAIT):
            while not server.started:
                assert not serving.done(), "the server stopped"
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(padded(HEAD) + padded(HEAD + 1))
            async with asyncio.timeout(WAIT):
                # The server closes the connection once it has answered.
                written = await reader.read()
        finally:
            writer.close()
    finally:
        server.should_exit = True
        await serving
    assert re.findall(rb"HTTP/1\.1 (\d{3}) ", written) == [b"200", b"431"]
    refusal = written[written.rindex(b"HTTP/1.1 ") :]
    # With the headers that uvicorn writes on every answer.
    assert b"\r\ndate: " in refusal
    assert b"\r\nserver: uvicorn\r\n" in refusal
    assert refusal.endswith(b'"detail":"a request\'s head has %d bytes at most"}' % HEAD)


async def test_the_api_s_server_answers_once_a_handshake_that_websockets_refuses(
    make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # A field past websockets' line (8,192 bytes, websockets 17.4, http11.py) in a head that
    # the api takes whole: websockets fails it some 8 KiB before the head ends, and uvicorn
    # 0.58 answered again for each piece after it, into the closed transport, which asyncio
    # warns of from its fifth write.
    head = b"GET / HTTP/1.1\r\n" + HOST + b"".join(field + b"\r\n" for field in WEBSOCKET)
    head += b"X-Long: " + b"a" * (HEAD - len(head) - len(b"X-Long: \r\n\r\n")) + b"\r\n\r\n"
    assert len(head) == HEAD
    loggers = [logging.getLogger("uvicorn.error"), logging.getLogger("asyncio")]
    for each in loggers:
        each.addHandler(caplog.handler)
    config = server_config(Application(), make_settings(), host="127.0.0.1", port=0, lifespan="off")  # type: ignore[arg-type]
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(WAIT):
            while not server.started:
                assert not serving.done(), "the server stopped"
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(head)
            async with asyncio.timeout(WAIT):
                written = await reader.read()
        finally:
            writer.close()
    finally:
        server.should_exit = True
        await serving
        for each in loggers:
            each.removeHandler(caplog.handler)
    # websockets' answer, not the api's own to a head too large.
    assert re.findall(rb"HTTP/1\.1 (\d{3}) ", written) == [b"431"]
    assert b"a request's head" not in written
    assert [each.getMessage() for each in caplog.records if each.levelno >= logging.WARNING] == []


# What the protocol was written against, and what to read again before either moves.
WRITTEN_AGAINST = {
    "uvicorn": (
        "0.58.0",
        "read uvicorn's protocols/http/httptools_impl.py and flow_control.py again against "
        "HttpProtocol (src/ai_cloud/entry/http.py): its data_received, which HttpProtocol's "
        "copies, and the callbacks, cycles, queue of pipelined requests and flow control that "
        "HttpProtocol builds on",
    ),
    "httptools": (
        "0.9.0",
        "try httptools' parser again, as uvicorn sets it, against what HttpProtocol "
        "(src/ai_cloud/entry/http.py) takes of it: no bare LF in a head or in a chunked body's "
        "framing, one Content-Length of digits at most, and a callback's exception as the "
        "context of the parser's error",
    ),
}


@pytest.mark.parametrize("package", sorted(WRITTEN_AGAINST))
def test_the_protocol_was_written_against_the_versions_that_run_it(package: str) -> None:
    written, again = WRITTEN_AGAINST[package]
    assert version(package) == written, (
        f"{package} is no longer {written}: {again}; then name the version read here"
    )

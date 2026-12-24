# SPDX-License-Identifier: MIT
"""The HTTP protocol that the api's server runs: uvicorn's own on httptools, but for limits on
what a request's head may hold (docs/decisions/0019-what-a-request-may-bring.md)."""

from enum import Enum
from typing import Any

import httptools
from uvicorn.protocols.http.flow_control import FlowControl
from uvicorn.protocols.http.httptools_impl import STATUS_LINE, HttpToolsProtocol

from ai_cloud.shared.problems import Problem

# uvicorn's line as its HTTP protocols answer 400 (uvicorn 0.58, httptools_impl.py and
# h11_impl.py).
INVALID = "Invalid HTTP request received."
# The blank line that ends a head, or a chunked body's trailer section (RFC 9112, 2.1, 7.1):
# llhttp, which httptools runs, takes no bare LF within a head, nor in a chunked body's
# framing, which holds no blank line before its end (tried 2026-12-23).
BLANK_LINE = b"\r\n\r\n"
# The bytes kept from a piece, for a blank line that begins in it.
KEPT = len(BLANK_LINE) - 1


class Refusal(Enum):
    """What the protocol refuses: its status, the line it logs, which names no value, and the
    detail of its answer, with the limit."""

    # RFC 9112, 3: "A server that receives a request-target longer than any URI it wishes to
    # parse MUST respond with a 414 (URI Too Long) status code."
    TARGET = 414, "Request target too long.", "a request's target has {} bytes at most"
    # RFC 6585, 5: 431 (Request Header Fields Too Large), "when the set of request header
    # fields in total is too large".
    HEAD = 431, "Request head too large.", "a request's head has {} bytes at most"
    FIELDS = 431, "Too many request fields.", "a request has {} header and trailer fields at most"
    # A chunked body's trailer section holds fields as a head does (RFC 9110, 6.5), which h11,
    # uvicorn's other parser, bounds as it does a head, with 431 for both (h11 0.16,
    # _connection.py).
    TRAILERS = (
        431,
        "Request trailer section too large.",
        "a request's trailer section, with the chunk framing before it, has {} bytes at most",
    )

    def __init__(self, status: int, line: str, detail: str) -> None:
        self.status = status
        self.line = line
        self.detail = detail


class _Refused(Exception):
    """Raised in a parser's callback: httptools gives it as the context of its own error
    (its parser.pyx, 0.9.0)."""

    def __init__(self, refusal: Refusal, limit: int) -> None:
        super().__init__(refusal.line)
        self.refusal = refusal
        self.limit = limit


class _Flow(FlowControl):
    """uvicorn's control of what a connection reads, which a refusal stops for good: an
    application owed its answer before the refused request resumes reading as it receives
    (uvicorn 0.58, httptools_impl.py), though what it would read is not served."""

    stopped = False

    def resume_reading(self) -> None:
        if not self.stopped:
            super().resume_reading()


class HttpProtocol(HttpToolsProtocol):
    """uvicorn's protocol on httptools, which bounds what a request's head holds: its target
    within ``max_target`` bytes, its head within ``max_head``, from the request line to the
    blank line after its fields, and its fields within ``max_fields``, its trailers' too.

    httptools holds a field until it ends, and uvicorn every field and the target, with no
    bound (uvicorn 0.58, httptools_impl.py; httptools 0.9.0, parser.pyx): a head of 10 MB was
    taken (the review of ai-cloud#56). The protocol feeds the parser what came a piece at a
    time, each no larger than the bytes that the head may still hold, and cut after a blank
    line, the first after a head's start being its end, and at a body's declared length: so it
    knows to the byte where each head ends, and answers 431 once the next byte would pass the
    limit. What a chunked body holds after its content, its framing and its trailer section,
    is bounded by the same size, counted by the piece, as h11 counts what it holds of an event
    by the read (h11 0.16, _connection.py): a piece that holds content too is counted as if
    the rest came after the content. What follows a chunked body's end in its piece is
    counted from the piece's last blank line, which ends a head, or a chunked body; in a body,
    from the line's second half, which may end a chunk. So the protocol may refuse early, by
    framing that came in one piece with content, or by content that came after a chunked
    body's end in its piece, past the piece's last blank line, never late.

    A refused request is answered once the requests before it are, in order (RFC 9112, 9.3.2),
    with ``connection: close``, and the connection closes, as uvicorn closes one that it cannot
    parse: it reads nothing more from the refusal on. Its line on ``uvicorn.error`` is dropped
    unless the access log is on (``ApiConfig``)."""

    def __init__(
        self,
        *args: Any,
        max_target: int,
        max_head: int,
        max_fields: int,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._max_target = max_target
        self._max_head = max_head
        self._max_fields = max_fields
        # What the connection refused, and the detail of its answer, once it has.
        self._refused: tuple[Refusal, str] | None = None
        # Whether the parser is in a head: between two requests, or before a head's blank line.
        self._in_head = True
        # The bytes counted toward the head, or toward a chunked body's framing and trailers.
        self._held = 0
        # The bytes that a body of a declared length still holds.
        self._due: int | None = None
        # The last bytes fed, for a blank line that two pieces part.
        self._tail = b""
        # What the piece being fed held: content bytes, and whether a head or a request ended
        # in it, and whether a request began in it, which past a head's end can only follow
        # a request's.
        self._content = 0
        self._head_ended = False
        self._ended = False
        self._began = False

    def connection_made(self, transport: Any) -> None:
        super().connection_made(transport)
        self._flow = self.flow = _Flow(transport)

    def data_received(self, data: bytes) -> None:
        if self._refused is not None:
            return
        self._unset_keepalive_if_required()
        view = memoryview(data)
        start = 0
        while start < len(data):
            room = self._max_head - self._held
            if room == 0:
                self._refuse(Refusal.HEAD if self._in_head else Refusal.TRAILERS, self._max_head)
                return
            stop = start + room
            if self._in_head:
                stop = self._head_end(data, start, stop)
            elif self._due is not None:
                stop = min(stop, start + self._due)
            if not self._feed(view[start:stop]):
                return
            start = stop

    def _head_end(self, data: bytes, start: int, stop: int) -> int:
        """Where a piece of a head that begins at ``start`` stops: past its first blank line,
        or at ``stop``."""
        seam = self._tail + data[start : start + KEPT]
        found = seam.find(BLANK_LINE)
        if found >= 0:
            return min(stop, start + found + len(BLANK_LINE) - len(self._tail))
        found = data.find(BLANK_LINE, start, stop)
        return stop if found < 0 else found + len(BLANK_LINE)

    def _feed(self, piece: memoryview) -> bool:
        """Feeds ``piece`` to the parser, as uvicorn feeds what came: whether the connection
        reads on."""
        in_head = self._in_head
        self._content = 0
        self._head_ended = self._ended = self._began = False
        try:
            self.parser.feed_data(piece)
        except httptools.HttpParserError as error:
            refused = error.__context__
            if isinstance(refused, _Refused):
                self._refuse(refused.refusal, refused.limit)
            else:
                self.logger.warning(INVALID)
                self.send_400_response(INVALID)
            return False
        except httptools.HttpParserUpgrade:
            # uvicorn hands the connection over, or serves the request as it came, and drops
            # the rest of what came with it.
            self._count(in_head, piece)
            if self._should_upgrade():
                self.handle_websocket_upgrade()
            else:
                self._unsupported_upgrade_warning()
            return False
        self._count(in_head, piece)
        self._tail = (self._tail + piece[-KEPT:].tobytes())[-KEPT:]
        return True

    def _count(self, in_head: bool, piece: memoryview) -> None:
        """Counts ``piece``, fed ``in_head`` or not, toward what the next bytes may hold."""
        if in_head and self._head_ended:
            # The piece stopped at the head's end.
            self._held = 0
        elif in_head:
            self._held += len(piece)
        elif self._ended and not self._began:
            # Past the request's end the piece held only empty lines, which hold nothing.
            self._held = 0
        elif self._began:
            # A request began where a chunked body ended, which ends with a blank line, as a
            # head does: counted from the piece's last, which no head holds before its end.
            seen = self._tail + piece.tobytes()
            self._held = len(seen) - seen.rfind(BLANK_LINE) - len(BLANK_LINE)
            if not self._in_head:
                # In its body, the line's second half may end a chunk whose content ends the
                # first, and counts.
                self._held += len(BLANK_LINE) // 2
        elif self._content:
            # As if all that was not content came after the content.
            self._held = len(piece) - self._content
        else:
            self._held += len(piece)

    def _refuse(self, refusal: Refusal, limit: int) -> None:
        self._refused = refusal, refusal.detail.format(limit)
        self.logger.warning(refusal.line)
        self._flow.stopped = True
        self._flow.pause_reading()
        cycle = self.cycle
        if self._in_head:
            # The refused request has no cycle: the last request's may still be answered.
            owed = cycle is not None and not cycle.response_complete
        elif cycle.response_started:
            # The request whose body came was answered, or its answer began: none can follow.
            self.transport.close()
            return
        else:
            queued = [entry for entry in self.pipeline if entry[0] is cycle]
            for entry in queued:
                self.pipeline.remove(entry)
            # The answers before it, when it waits for them; or its application hears no more.
            owed = bool(queued)
            if not owed:
                cycle.disconnected = True
                cycle.message_event.set()
        if not owed:
            self._answer()

    def _answer(self) -> None:
        """Answers the refused request, and closes the connection."""
        assert self._refused is not None
        refusal, detail = self._refused
        response = Problem(refusal.status, detail).response()
        content = [STATUS_LINE[refusal.status]]
        for name, value in [*self.server_state.default_headers, *response.raw_headers]:
            content.extend([name, b": ", value, b"\r\n"])
        content.extend([b"connection: close\r\n", b"\r\n", response.body])
        self.transport.write(b"".join(content))
        self.transport.close()

    def on_response_complete(self) -> None:
        if self._refused is None or self.pipeline or self.transport.is_closing():
            super().on_response_complete()
            return
        # The last answer owed before the refused request's.
        self.server_state.total_requests += 1
        self._answer()

    # Parser callbacks
    def on_message_begin(self) -> None:
        self._began = True
        super().on_message_begin()

    def on_url(self, url: bytes) -> None:
        if len(self.url) + len(url) > self._max_target:
            raise _Refused(Refusal.TARGET, self._max_target)
        super().on_url(url)

    def on_header(self, name: bytes, value: bytes) -> None:
        if len(self.headers) == self._max_fields:
            raise _Refused(Refusal.FIELDS, self._max_fields)
        super().on_header(name, value)

    def on_headers_complete(self) -> None:
        self._in_head = False
        self._head_ended = True
        # httptools takes one Content-Length at most, of digits, and none beside
        # Transfer-Encoding (llhttp's strict mode, tried 2026-12-23).
        declared = [value for name, value in self.headers if name == b"content-length"]
        self._due = int(declared[0]) if declared else None
        super().on_headers_complete()

    def on_body(self, body: bytes) -> None:
        self._content += len(body)
        if self._due is not None:
            self._due -= len(body)
        super().on_body(body)

    def on_message_complete(self) -> None:
        self._in_head = True
        self._ended = True
        super().on_message_complete()

# SPDX-License-Identifier: MIT
import http.server
import json
import logging
import sys
import threading
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx2
import pytest

from ai_cloud.shared.logs import (
    JsonFormatter,
    LoggingSettings,
    TextFormatter,
    configure_logging,
    fields,
)


def record(exc_info: tuple | None = None, **extra: object) -> logging.LogRecord:
    """An INFO record, ``device d1 connected``, with ``extra``."""
    return logging.getLogger("ai_cloud.test").makeRecord(
        "ai_cloud.test",
        logging.INFO,
        __file__,
        1,
        "device %s connected",
        ("d1",),
        exc_info,
        extra=extra,
    )


def test_json_has_what_every_record_has_then_its_fields() -> None:
    entry = json.loads(JsonFormatter().format(record(device="d1", turns=3)))
    assert entry.pop("time").endswith("+00:00")
    assert entry == {
        "level": "INFO",
        "logger": "ai_cloud.test",
        "message": "device d1 connected",
        "device": "d1",
        "turns": 3,
    }


def test_json_time_is_the_record_s() -> None:
    made = record()
    made.created = 1_800_000_000.25
    entry = json.loads(JsonFormatter().format(made))
    assert datetime.fromisoformat(entry["time"]).timestamp() == 1_800_000_000.25


def test_json_fields_never_hide_what_every_record_has() -> None:
    entry = json.loads(JsonFormatter().format(record(level="quiet", logger="other")))
    assert entry["level"] == "INFO"
    assert entry["logger"] == "ai_cloud.test"


def test_json_writes_any_value_and_the_exception() -> None:
    try:
        raise RuntimeError("broken")
    except RuntimeError:
        made = record(sys.exc_info(), turns={3})
    entry = json.loads(JsonFormatter().format(made))
    assert entry["turns"] == "{3}"
    assert entry["exception"].startswith("Traceback")
    assert "RuntimeError: broken" in entry["exception"]


def test_uvicorn_s_coloured_copy_is_not_a_field() -> None:
    assert fields(record(color_message="\x1b[1mdevice\x1b[0m", device="d1")) == {"device": "d1"}


def test_what_a_person_said_is_not_a_field() -> None:
    """LiveKit Agents marks the fields that hold it, such as a transcript, and logs them at
    DEBUG (telemetry/pii.py, 1.9.7)."""
    said = record(**{"lk.pii.user_transcript": "hunter2", "device": "d1"})
    assert fields(said) == {"device": "d1"}
    for formatter in (JsonFormatter(), TextFormatter()):
        assert "hunter2" not in formatter.format(said)


def test_text_puts_the_fields_after_the_message() -> None:
    assert (
        TextFormatter()
        .format(record(device="d1"))
        .endswith("INFO    ai_cloud.test: device d1 connected device='d1'")
    )
    assert TextFormatter().format(record()).endswith("ai_cloud.test: device d1 connected")


# The HTTP client's loggers: httpx2's, and httpcore2's below it.
CLIENT = ("httpx2", "httpcore2")
# Those, the requests' to the agent's health check, and the sessions with Google's models.
QUIET = (*CLIENT, "aiohttp.access", "websockets")


@pytest.fixture
def root_logger() -> Iterator[logging.Logger]:
    """The root logger, put back as it was, and the HTTP client's levels."""
    root, quiet = logging.getLogger(), [logging.getLogger(name) for name in QUIET]
    handlers, level, levels = root.handlers[:], root.level, [each.level for each in quiet]
    yield root
    root.handlers[:] = handlers
    root.setLevel(level)
    for each, kept in zip(quiet, levels, strict=True):
        each.setLevel(kept)


@pytest.mark.parametrize(("form", "formatter"), [("json", JsonFormatter), ("text", TextFormatter)])
def test_configure_sets_the_level_and_the_form(
    root_logger: logging.Logger, form: str, formatter: type[logging.Formatter]
) -> None:
    configure_logging(LoggingSettings(level="WARNING", format=form))  # type: ignore[arg-type]
    assert root_logger.level == logging.WARNING
    [handler] = root_logger.handlers
    assert isinstance(handler, logging.StreamHandler)
    assert handler.stream is sys.stderr
    assert type(handler.formatter) is formatter


@pytest.mark.parametrize(
    ("level", "kept"),
    [("DEBUG", logging.WARNING), ("INFO", logging.WARNING), ("ERROR", logging.ERROR)],
)
@pytest.mark.parametrize("library", QUIET)
def test_configure_keeps_out_what_these_libraries_log(
    root_logger: logging.Logger, level: str, kept: int, library: str
) -> None:
    configure_logging(LoggingSettings(level=level, format="json"))  # type: ignore[arg-type]
    assert logging.getLogger(library).level == kept


class Redirecting(http.server.BaseHTTPRequestHandler):
    """A publisher that sends each request on to a signed address."""

    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header("Location", "/v1/stable.json?signature=secret")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: Any) -> None:
        pass


class Kept(logging.Handler):
    """The records that reach it."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_configure_keeps_out_webrtc_s_own_records(
    root_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    """Which hold the passwords of a room's connections. Each comes as LiveKit's library logs
    it (livekit 1.3.0, _ffi_client.py), or already formatted, straight to the handlers, from
    a conversation's process (LiveKit Agents' ipc/log_queue.py, 1.9.7)."""
    configure_logging(LoggingSettings(level="INFO", format="text"))
    livekit = logging.getLogger("livekit")
    record = logging.makeLogRecord(
        {"name": "livekit", "levelno": logging.ERROR, "msg": "libwebrtc:67:webrtc - (hunter2)"}
    )
    livekit.warning("%s:%s:%s - %s", "libwebrtc", 67, "webrtc", "Cand[:0:hunter2]")
    livekit.callHandlers(record)
    livekit.warning("%s:%s:%s - %s", "livekit::room", 12, "livekit::room", "reconnecting")
    logging.getLogger("livekit.agents").warning("libwebrtc: the agent's")
    said = capsys.readouterr().err
    assert "hunter2" not in said
    assert "reconnecting" in said
    assert "libwebrtc: the agent's" in said


def test_configure_keeps_out_what_livekit_s_library_says_of_a_room_that_closes(
    root_logger: logging.Logger, capsys: pytest.CaptureFixture[str]
) -> None:
    """As it logged it in the deployment's CI, 2026-12-29; its other errors are kept."""
    configure_logging(LoggingSettings(level="INFO", format="text"))
    module = "livekit::rtc_engine::rtc_session"
    livekit = logging.getLogger("livekit")
    for message in ("publisher data channel '_lossy' closed unexpectedly", "it broke"):
        livekit.error("%s:%s:%s - %s", module, 742, module, message)
    said = capsys.readouterr().err
    assert "_lossy" not in said
    assert "it broke" in said


def test_no_record_of_the_http_client_holds_a_request(root_logger: logging.Logger) -> None:
    """At DEBUG, the cloud's own records are kept, and none of the HTTP client's: neither the
    publisher's address nor its answer's Location, which holds a signature."""
    configure_logging(LoggingSettings(level="DEBUG", format="json"))
    kept = Kept()
    root_logger.addHandler(kept)
    server = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        logging.getLogger("ai_cloud.updates").debug("the cloud's own")
        address = f"http://127.0.0.1:{server.server_port}/v1/stable.json"
        answer = httpx2.get(address, trust_env=False)  # straight to it, past any proxy
    finally:
        server.shutdown()
        server.server_close()
    assert answer.status_code == 302
    assert [record.getMessage() for record in kept.records] == ["the cloud's own"]

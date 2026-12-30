# SPDX-License-Identifier: MIT
"""Logs: structured, and without content (docs/architecture.md, Observability; PRIV-5).

Every process logs through the standard library's ``logging``, as uvicorn and LiveKit
Agents do. A record's fields come from ``extra``::

    log.info("device connected", extra={"device": device_id})

What a user says, hears or is shown never goes in a log, nor does a secret. In
production each record is a JSON object on one line, for the machine that collects
them; in development, a line of text for a person.
"""

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any, Literal

from ai_cloud.shared.config import Settings

TEXT_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

# What every record has (logging.LogRecord's attributes), which is not a field of its own.
_RECORD = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
# uvicorn's copy of each of its messages, with colours.
_NOT_FIELDS = frozenset({"color_message"})
# How LiveKit Agents marks what holds a person's words among the fields of its records: its
# console colours those fields, and its telemetry can drop them (telemetry/pii.py, 1.9.7).
_PERSONAL = "lk.pii."
# Libraries whose records below WARNING hold what no log may (SEC-5): httpx2 logs each
# request's whole address at INFO (httpx2 2.16, _client.py, "HTTP Request: GET <url>"), a
# password or a signed address's signature included; httpcore2, below it, logs each step of
# a request at DEBUG with what the step took and gave (httpcore2 2.16, _trace.py): the host,
# and the answer's header fields, a redirect's Location and a Set-Cookie included.
# aiohttp logs each request to the agent's health check at INFO, one every half a minute
# (LiveKit Agents' utils/http_server.py, 1.9.7), as uvicorn would the api's ([api] access_log).
# websockets, which Google's SDK opens its Live API's sessions with, logs at DEBUG each header of a
# connection, the key's included, and the beginning of each message, which holds what someone said
# (websockets 17.4, client.py, protocol.py).
_QUIET = ("httpx2", "httpcore2", "aiohttp.access", "websockets")
# WebRTC's own records, which LiveKit's library hands on under its own logger, each after its
# target (livekit 1.3.0, _ffi_client.py): none is kept. At WARNING, they give the addresses and
# the passwords of a room's connections (WebRTC's peer_connection.cc, "Candidate has an unknown
# component", its ICE pwd), and at ERROR, how each connection closed as it should. What goes
# wrong for the cloud, the library says itself, or raises.
_LIVEKIT, _WEBRTC = "livekit", "libwebrtc:"
# What the library logs at ERROR, three times, as LiveKit closes a room, when it sees its
# channels close before it reads that the room did: it means to say so only of a channel that
# closes alone (livekit/rust-sdks, rtc_session.rs, `disconnecting`, read 2026-12-30). Rooms
# close so after every conversation, and the agent hears of each by the room itself.
_CHANNEL_CLOSED = re.compile(
    r"livekit::rtc_engine\b.* - publisher data channel .* closed unexpectedly"
)


class LoggingSettings(Settings):
    # The least severe records kept.
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    # json: an object per line, for a machine; text: for a person.
    format: Literal["json", "text"]


def configure_logging(settings: LoggingSettings) -> None:
    """Send this process's records to the standard error, as ``settings`` say."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if settings.format == "json" else TextFormatter())
    # On the handler: the records of a conversation's process come to the agent's handlers past
    # its loggers' filters (LiveKit Agents' ipc/log_queue.py, 1.9.7).
    handler.addFilter(_kept)
    logging.basicConfig(level=settings.level, handlers=[handler], force=True)
    for name in _QUIET:
        logging.getLogger(name).setLevel(max(logging.WARNING, logging.getLogger().level))


def _kept(record: logging.LogRecord) -> bool:
    if record.name != _LIVEKIT:
        return True
    message = record.getMessage()
    return not message.startswith(_WEBRTC) and not _CHANNEL_CLOSED.fullmatch(message)


class JsonFormatter(logging.Formatter):
    """A record as a JSON object: its time (RFC 3339, UTC), level, logger and message,
    then its fields, and its exception if it has one."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in fields(record).items():
            entry.setdefault(key, value)  # a field never hides what every record has
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return json.dumps(entry, default=str)


class TextFormatter(logging.Formatter):
    """A record as a line of text, its fields after the message as ``key=value``."""

    def __init__(self) -> None:
        super().__init__(TEXT_FORMAT)

    def formatMessage(self, record: logging.LogRecord) -> str:
        text = super().formatMessage(record)
        extra = " ".join(f"{key}={value!r}" for key, value in fields(record).items())
        return f"{text} {extra}" if extra else text


def fields(record: logging.LogRecord) -> dict[str, Any]:
    """The fields ``extra`` gave a record, but the personal ones."""
    return {
        key: value
        for key, value in vars(record).items()
        if key not in _RECORD and key not in _NOT_FIELDS and not key.startswith(_PERSONAL)
    }

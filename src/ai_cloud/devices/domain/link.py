# SPDX-License-Identifier: MIT
"""The control channel's session, as the cloud link 3.16 has it, with 3.18's rules for a
resumed session of an older version and for the Drop In setting, without I/O
(platform/protocols/cloud/README.md: The control channel, Staying connected, Resuming a
session, Messages, The session, Errors, Updates, Update notices, Update requests, A device
that lost its data, Update required, Drop In, Opening set-up).

A device opens a WebSocket with its access token and says its ``hello`` first; the cloud
answers with its own. Each side numbers what it sends in the session, but for the messages
that open, keep and end it: a number not above the last one handled is a duplicate, and one
that skips a number ends the session. What a device sends is checked against the
protocol's schema (SEC-14), and errors name where a message is wrong, never what it holds.
A frame that has no number for an error to answer ends the session (Messages, Validation).

A session outlives its connection: a hello that names it resumes it, under the terms that
its first hello set, with what each side sent after the other's ``received`` sent again
(Resuming a session; docs/decisions/0013-resuming-sessions.md). It keeps its version, which a
cloud of before may have begun below the hello's: the cloud then holds none of a field that a
device.changed of that version cannot carry, ``update`` before 3.8, ``drop_in`` before 3.15
and ``setup`` before 3.16 (``carried``), and ends the session once quiet, from the device's
first ping, with ``bye`` ``newer_version``, for one of the newer version (The session, hello:
A resuming hello; ai-platform's ADR-0035, decisions 1 and 3).

The cloud refuses a hello below the lowest version that it allows, of the link or of the
device's software, with ``bye`` ``update_required``, and keeps what the device said it is and
how its updates go all the same (Update required; docs/decisions/0014-updates.md).

A hello comes before the session's version is agreed, so that its fields keep the meaning
that every minor of its major reads, as ``progress`` does since 3.14 (The session, hello;
Updates). The cloud reads it at the minor that it names, which comes to reading it at the
lower of that and its own: each rule that a minor added holds from that minor, at or below
the cloud's own (``CHANNELS_MINOR``, ``CHOICES_MINOR``).

A device's report of its updates names the choices that it holds only as its defaults, since
3.12. The cloud keeps those that it does not name, its owner's, apart from the report, and its
hello gives them back to a device whose hello names them (A device that lost its data;
ai-platform's ADR-0023). It keeps no Drop In setting to give back, since 3.18: a device that
loses its data starts from off, for a turn-off on it may never have reached the cloud (Drop
In; ai-platform's ADR-0035, decision 2).

A device that opens set-up on request says whether set-up is open on it in ``setup``, since
3.16, which the cloud keeps as it last reported it, and relays the app's request to open it
with ``setup.open`` (Opening set-up; ai-platform's ADR-0029).
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum, IntEnum, StrEnum
from typing import Any
from uuid import UUID

from ai_cloud.devices.domain.model import (
    Allowed,
    Carried,
    Description,
    Device,
    Kept,
    Reported,
    UpdateReport,
)
from ai_cloud.shared.protocols import Schema, Unreadable, read_json

# Fixed by the cloud link (platform/protocols/cloud/README.md).
PROTOCOL = "cloud"  # its schema, platform/protocols/cloud/schema.json
MAJOR, MINOR = 3, 19  # the version the cloud speaks
# Update required: the handshake of a major that the cloud no longer speaks gets 410 Gone.
GONE = "This version of the cloud link is no longer spoken: update the device."


def path(major: int) -> str:
    """The cloud's address for ``major``: the path carries the major version."""
    return f"/device/v{major}/link"


PATH = path(MAJOR)
LEAVE_MINOR = 2  # leave: "in a session of 3.2 or later only"
UPDATE_MINOR = 8  # device.changed's update: "only in a session of 3.8 or later"
# update.notice and the update requests: "in a session of 3.9 or later" (Update notices,
# Update requests).
CHANNELS_MINOR = 9
# An update's defaults, and the hello's choices: "a report of a session below 3.12 names
# nothing", and the choices go "in a session of 3.12 or later" (A device that lost its data).
CHOICES_MINOR = 12
# A device's drop_in and drop_in.configure: a hello "which a cloud of before ignores", and the
# rest "only in a session of 3.15 or later" (Drop In).
DROP_IN_MINOR = 15
# A device's setup and setup.open: a hello "which a cloud of before ignores", a device.changed
# "in a session of 3.16 or later", and setup.open "only in a session of 3.16 or later, to a
# device whose latest hello carries setup" (Opening set-up).
SETUP_MINOR = 16
# The media of the conversations that the cloud opens: LiveKit's rooms, which a hello offers
# in its media (Conversations, The room; docs/decisions/0021-livekit-rooms.md).
LIVEKIT = "livekit"
CONVERSATION_START = "conversation.start"
CONVERSATION_END = "conversation.end"
MAX_MESSAGE = 1 << 20  # Messages, Sizes: "A message holds up to 1 MiB of UTF-8"
UNNUMBERED = frozenset({"hello", "ping", "pong", "reconnect", "bye"})  # Resuming, Numbers
LARGEST_SEQ = 2**53 - 1  # $defs/seq: what a JSON number holds exactly
# Staying connected, since 3.10: the cloud closes a connection "from which nothing has come for
# three intervals", one and a half times the two within which the device sees a loss, so that
# the device sees it first, as MQTT 5's server waits one and a half Keep Alives (§3.1.2.10).
# Since 3.11, they are "timed from when it reads the device's `hello`", and "it waits its
# `hello_timeout` longer for the first message after that `hello`, since the device pings only
# once it reads the cloud's, which may take that long to reach it".
SILENT_PINGS = 3
# And one to which nothing could be sent for as long. A device whose pongs stop coming sees
# that loss too, within two intervals of its first ping that gets none, while the cloud's wait
# starts once a send cannot leave, no sooner than the device stopped taking: a wait of two
# would tie with the device, as silence did before 3.10.
STALLED_PINGS = SILENT_PINGS
MAX_ERROR = 1024  # $defs/error, message
MAX_BYE = 256  # $defs/bye, message: $defs/short_text
MAX_SECONDS = 86_400  # $defs/seconds
# The versions that a session's notices named, which it keeps to send each once: as many as a
# channel file lists releases (platform/protocols/updates/schema.json, $defs/channel_file,
# releases' maxItems), past which the oldest is forgotten.
NOTICED = 128
# What a bye no_hello says, for the device's logs: which of its two causes ended the session
# (hello; the first, as the example first-message.json has it).
NOT_FIRST = "the first message was not a hello"
NOT_IN_TIME = "the hello did not come in time"
_VERSION = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})")  # $defs/version: major.minor


class Bye(StrEnum):
    """Why the cloud ends a session (The session, bye)."""

    # A newer connection of the device took over.
    REPLACED = "replaced"
    # The device is no longer registered: removed, or gone with its home.
    REVOKED = "revoked"
    # Its hello did not come in time, or another message came before it.
    NO_HELLO = "no_hello"
    # Its hello named another major version than the path.
    UNSUPPORTED_PROTOCOL = "unsupported_protocol"
    # A message skipped a number.
    OUT_OF_SEQUENCE = "out_of_sequence"
    # A frame that the cloud cannot answer: it could not be read, it had no number, or it
    # was a hello, a ping, a pong or a reconnect that failed the schema (Messages,
    # Validation).
    INVALID_MESSAGE = "invalid_message"
    # The cloud's own failure, as a side takes a reason it does not know (Messages, Unknown
    # content).
    ERROR = "error"
    # The device left its home, as its leave asked (leave). Since 3.2.
    LEFT = "left"
    # The device needs an update: its version of the link, or its software, is below the
    # lowest that the cloud allows (Update required).
    UPDATE_REQUIRED = "update_required"
    # The session, resumed, is of a version below both the cloud's and the device's: the cloud
    # ends it once quiet, for a new session of the newer version (The session, hello: A
    # session older than both sides). Since 3.18.
    NEWER_VERSION = "newer_version"


class EndReason(StrEnum):
    """Why the cloud ends a conversation, as its conversation.end says (Conversations,
    Ending): the reasons that the api and the worker give. The agent has others of its own
    (the conversation module's ``Outcome``), and a device's, the cloud keeps as it says
    them."""

    # The person of a Drop In hung up, or its record was deleted.
    USER = "user"
    # What allowed a Drop In went: the service's switch, the person's place in the home, the
    # session of their app, or the device's place in the home. Since 3.15.
    NOT_ALLOWED = "not_allowed"
    # The cloud no longer knows the conversation.
    LOST = "lost"
    # Anything else: a Drop In that the device neither joined nor refused in time, one that a
    # device's new session left out, or one whose room LiveKit closed; and another
    # conversation whose device left its home, or asked for a new one, whose room did not
    # open, or whose agent left it.
    ERROR = "error"


class Code(StrEnum):
    """The errors the cloud answers a device's message with (Errors)."""

    INVALID_MESSAGE = "invalid_message"
    # A budget or a quota is spent, for a conversation.request (Conversations, Opening one).
    LIMIT_REACHED = "limit_reached"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"
    INTERNAL = "internal"


class Close(IntEnum):
    """How the cloud closes a connection: WebSocket's close codes (RFC 6455, 7.4.1, and
    IANA's registry for 1012)."""

    # After a bye, from either side.
    NORMAL = 1000
    # A frame that breaks WebSocket's own rules: "protocol error". The server closes with it
    # (RFC 6455, 5.1 to 5.5 and 7.4.1), and either side may; both then end the session
    # (Messages, Validation, since 3.6).
    PROTOCOL_ERROR = 1002
    # Text that is no UTF-8: "invalid frame payload data". The server closes with it (RFC
    # 6455, 8.1), and either side may; both then end the session (Messages, Validation,
    # since 3.5).
    INVALID_TEXT = 1007
    # Frames below the session broke the link's rules for them: "policy violation". The
    # server closes with it (Messages, Frames, since 3.4).
    POLICY = 1008
    # A message larger than MAX_MESSAGE: "message too big". The server closes with it, and
    # either side may; both then end the session (Messages, Sizes).
    TOO_BIG = 1009
    # The cloud failed: the device connects again.
    INTERNAL = 1011
    # After reconnect: the cloud restarts, and the device connects again at once.
    RESTART = 1012
    # A newer connection resumed the session: "taken over", the link's first of WebSocket's
    # private codes (RFC 6455, 7.4.2), with no bye, which would end the session (Resuming a
    # session, Taken over, since 3.7).
    TAKEN_OVER = 4000


@dataclass(frozen=True)
class Closed:
    """A channel that closed, with the close code it closed with, if it had one."""

    code: int | None = None


@dataclass(frozen=True)
class Message:
    """A message that the cloud can answer (Messages, Validation): a JSON object that every
    side can hold, whose type is text, and which has its number unless its type has none."""

    type: str
    # None for the types that open, keep and end the numbering.
    seq: int | None
    body: dict[str, Any]


@dataclass(frozen=True)
class Unanswerable:
    """A frame that the cloud cannot answer, which ends the session with ``bye``
    ``invalid_message``: why, in a few words that name no value."""

    why: str


class Number(Enum):
    """Where a numbered message stands against the last one handled from its side."""

    # The next one: it is handled.
    NEXT = "next"
    # Not above the last one: sent again, and handled already (SES-6).
    DUPLICATE = "duplicate"
    # It skipped a number: the session ends.
    SKIPPED = "skipped"


@dataclass(frozen=True)
class Resume:
    """The session that a hello resumes, and the last number its device received in it."""

    session: UUID
    received: int


@dataclass(frozen=True)
class DeviceHello:
    """What a device's hello says, and what its device.changed changed since."""

    # The minor version it speaks, of the cloud's major.
    minor: int
    # What it is.
    description: Description
    # Its time zone, its languages in its owner's order, and the safety classes its owner
    # allows.
    time_zone: str
    languages: tuple[str, ...]
    allowed_classes: tuple[str, ...]
    # Its updates, if it updates itself: since 3.8.
    update: UpdateReport | None
    # Whether its Drop In is on, if it takes Drop Ins: since 3.15.
    drop_in: bool | None
    # Whether set-up is open on it, if it opens set-up on request: since 3.16.
    setup: bool | None
    # The conversation it is in, if it is in one.
    conversation: UUID | None
    # Whether it holds conversations in the cloud's media: its hello says conversations, and
    # offers livekit among its media (The session, hello).
    conversations: bool
    # The session it resumes, if it resumes one.
    resume: Resume | None
    # The terms that a session's first hello sets, which a hello that resumes it keeps: its
    # protocol, device, conversations and media, as the SHA-256 of one text that is the same
    # for the same terms (The session, hello: A resuming hello), so that what a device adds
    # to them costs its session's record 64 characters, whatever their size. The cloud
    # reads no events yet.
    terms: str

    @property
    def session_minor(self) -> int:
        """The minor version of a new session: the lower of its own and the cloud's."""
        return min(MINOR, self.minor)

    @property
    def reported(self) -> Reported:
        """What it reports that the registry keeps."""
        return Reported(self.update, self.drop_in, self.allowed_classes, self.setup)

    def changed(self, message: dict[str, Any], reported: Reported) -> DeviceHello:
        """The hello as a valid ``device.changed`` changes it, with ``reported``, what the
        cloud reads of the message's ``update``, ``drop_in`` and ``setup`` in the session."""
        changes: dict[str, Any] = {}
        if reported.update is not None:
            changes["update"] = reported.update
        if reported.drop_in is not None:
            changes["drop_in"] = reported.drop_in
        if reported.setup is not None:
            changes["setup"] = reported.setup
        if "time_zone" in message:
            changes["time_zone"] = message["time_zone"]
        for name in ("languages", "allowed_classes"):
            if name in message:
                changes[name] = tuple(message[name])
        return replace(self, **changes)


@dataclass(frozen=True)
class Record:
    """What the cloud keeps of a session for its device to resume it (Resuming a session):
    whose it is, under which registration, its terms and its version; then the last number
    handled from the device, the last one sent, and the text of each message sent that the
    device has not said it received, in order, up to ``replay`` of them; and the versions
    that the session's notices named, which the cloud sends at most once a session (Update
    notices), up to ``NOTICED``; and whether the cloud's hello said that it holds
    conversations with the device, a term of the session, which a resumed hello says again
    (The session, hello: A resuming hello)."""

    session: UUID
    device_id: UUID
    registered: datetime
    terms: str
    minor: int
    received: int = 0
    sent: int = 0
    kept: tuple[str, ...] = ()
    noticed: tuple[str, ...] = ()
    conversations: bool = False


class Claim(StrEnum):
    """Why a hello that resumes a session cannot take it now: it waits for the connection that
    holds it to hand it over, or the device gets a new session."""

    # A connection holds it, and is to hand it over.
    WAITING = "waiting"
    # The cloud no longer holds it: ended, lapsed, lost, or not the device's newest.
    GONE = "gone"
    # It is the device's under a registration that was removed since (SEC-6).
    REGISTRATION = "registration"
    # The hello changed the session's terms.
    TERMS = "terms"
    # The cloud no longer speaks the session's version.
    VERSION = "version"
    # A newer connection of the device claimed it since, or took it: it goes on there.
    SUPERSEDED = "superseded"


class Keeping(Enum):
    """What a check finds of the session that a connection holds."""

    # Still the connection's.
    HELD = "held"
    # A newer connection resumes it: the older one is taken over.
    TAKEN = "taken"
    # A newer connection has a new session: the older one's is replaced.
    REPLACED = "replaced"
    # Lost, as Redis may lose it (ADR-0008): the session goes on, and its next loss ends it.
    MISSING = "missing"


class Handing(Enum):
    """What became of a session that its connection gave up, without a bye."""

    # Handed to the newer connection that resumes it.
    HANDED = "handed"
    # Kept for resume_window.
    PARKED = "parked"
    # No longer the connection's to give: replaced, or lost.
    LOST = "lost"


def encode(message: dict[str, Any]) -> str:
    """``message`` as one text frame's JSON."""
    return json.dumps(message, separators=(",", ":"), allow_nan=False)


def numbered(message: dict[str, Any], seq: int) -> str:
    """``message`` of the cloud's as it sends it, numbered ``seq``: its type first, so that
    what is kept of it tells its type from its beginning (``ended``)."""
    return encode({"type": message["type"], "seq": seq, **message})


_ENDING = encode({"type": CONVERSATION_END})[:-1]  # how a numbered conversation.end begins
_STARTING = encode({"type": CONVERSATION_START})[:-1]  # and a numbered conversation.start


def ended(kept: Iterable[str]) -> set[UUID]:
    """The conversations that the cloud's ``kept`` messages, as ``numbered`` wrote them, end.
    Only a conversation.end is read whole: its beginning tells it, so that a resume does not
    parse every large message it sends again."""
    return {UUID(json.loads(text)["conversation"]) for text in kept if text.startswith(_ENDING)}


def starts(kept: Iterable[str]) -> dict[UUID, int]:
    """The conversations that the cloud's ``kept`` messages start, with the number of each
    start, read as ``ended`` reads the ends."""
    started: dict[UUID, int] = {}
    for text in kept:
        if text.startswith(_STARTING):
            message = json.loads(text)
            started[UUID(message["conversation"])] = message["seq"]
    return started


def conversation_end(conversation: UUID, reason: str) -> dict[str, Any]:
    """The cloud's end of ``conversation``, for ``reason``, to number and send (Conversations,
    Ending)."""
    return {"type": CONVERSATION_END, "conversation": str(conversation), "reason": reason}


def read_message(frame: str | bytes) -> Message | Unanswerable:
    """The message that ``frame`` holds, if the cloud can answer it; otherwise why not. JSON
    that every side cannot hold is refused alike, however far its reader got (ai-platform's
    ADR-0014)."""
    if isinstance(frame, bytes):
        # One message per text frame (The control channel).
        return Unanswerable("a binary frame")
    try:
        body = read_json(frame)
    except Unreadable as why:
        return Unanswerable(f"not JSON that every side can hold: {why}")
    if not isinstance(body, dict):
        return Unanswerable("not a JSON object")
    kind = body.get("type")
    if not isinstance(kind, str):
        return Unanswerable("no type that is text")
    if kind in UNNUMBERED:
        return Message(kind, None, body)
    seq = seq_of(body)
    if seq is None:
        return Unanswerable("a numbered type without its number")
    return Message(kind, seq, body)


def seq_of(message: dict[str, Any]) -> int | None:
    """A message's number, if it has one that the schema allows: an integer, which JSON
    Schema also reads in a number such as ``1.0``."""
    seq = message.get("seq")
    if isinstance(seq, float) and seq.is_integer():
        seq = int(seq)
    if isinstance(seq, bool) or not isinstance(seq, int) or not 1 <= seq <= LARGEST_SEQ:
        return None
    return seq


def number(received: int, seq: int) -> Number:
    """Where the message ``seq`` stands, after the one numbered ``received``."""
    if seq <= received:
        return Number.DUPLICATE
    return Number.NEXT if seq == received + 1 else Number.SKIPPED


def read_hello(first: Message, schema: Schema) -> DeviceHello | Bye | Unanswerable:
    """The device's hello, if its first message is one that the cloud can take; otherwise why
    the session ends. ``schema`` checks a device's messages."""
    if first.type != "hello":
        if first.seq is None and (problem := schema.problem(first.body)) is not None:
            # A ping, a pong or a reconnect that fails, which no error can answer, whenever
            # it comes (Messages, Validation).
            return Unanswerable(f"{first.type}: {problem}")
        # The hello did not come first.
        return Bye.NO_HELLO
    message = first.body
    version = message.get("protocol")
    major_minor = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if major_minor is not None and int(major_minor[1]) != MAJOR:
        # Another major's hello need not match this one's schema.
        return Bye.UNSUPPORTED_PROTOCOL
    if (problem := schema.problem(message)) is not None:
        # A hello that fails has no number for an error to answer (The session, hello).
        return Unanswerable(f"hello: {problem}")
    # The schema allows major.minor only.
    minor = int(message["protocol"].partition(".")[2])
    device = message["device"]
    update = message.get("update")
    drop_in = message.get("drop_in") if minor >= DROP_IN_MINOR else None
    setup = message.get("setup") if minor >= SETUP_MINOR else None
    conversation = message.get("conversation")
    resume = message.get("resume")
    return DeviceHello(
        minor=minor,
        description=Description(device["kind"], device["model"], device["software"]),
        time_zone=message["time_zone"],
        languages=tuple(message["languages"]),
        allowed_classes=tuple(message["allowed_classes"]),
        update=None if update is None else read_update(update, minor),
        drop_in=None if drop_in is None else drop_in["on"],
        setup=None if setup is None else setup["open"],
        conversation=None if conversation is None else UUID(conversation),
        conversations=message["conversations"] and LIVEKIT in message["media"],
        resume=None
        if resume is None
        # $defs/count is an integer, which JSON Schema also reads in a number such as 1.0.
        else Resume(UUID(resume["session"]), int(resume["received"])),
        terms=hashlib.sha256(
            json.dumps(
                {name: message[name] for name in ("protocol", "device", "conversations", "media")},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest(),
    )


def read_update(update: Mapping[str, Any], minor: int) -> UpdateReport:
    """What the cloud reads of a valid ``update``, from a hello that speaks version ``minor``
    of the link, or from a session of it: one below 3.12 names no ``defaults``, so that each
    of its choices is the owner's (A device that lost its data)."""
    report = UpdateReport.read(update)
    return report if minor >= CHOICES_MINOR else replace(report, defaults=frozenset())


def carried(minor: int) -> Carried:
    """What a session of version ``minor`` carries of a device's reports: a field from the
    minor whose device.changed carries it (The session, hello: A resuming hello; ai-platform's
    ADR-0035, decision 1)."""
    return Carried(
        update=minor >= UPDATE_MINOR, drop_in=minor >= DROP_IN_MINOR, setup=minor >= SETUP_MINOR
    )


def given_by(device: Device, required: bool) -> tuple[int, int] | None:
    """The version of the cloud link by which the app API gives ``device``'s update fields and
    ``actions``: that of its latest session, or, while it is ``required``, and so has no
    session, that of its latest hello, which the cloud keeps when it refuses it (the app API
    1.23, Reading a home's devices; ai-platform's ADR-0035, decision 4)."""
    return device.link if required else device.session_link


def given_update(
    report: UpdateReport | None, link: tuple[int, int] | None
) -> dict[str, Any] | None:
    """The fields of a device's ``report`` of its updates that the app API gives by ``link``
    (``given_by``), or None when it gives none: those of the cloud link 3.8 by one of 3.8 or
    later, and its ``channels`` and an install's ``waiting_for`` only by one of 3.9 or later,
    which added them. A device of 3.9 that resumes a session of 3.8 reports them all the same
    (the app API 1.23, Reading a home's devices: update, "given as those above, from the
    cloud link 3.9")."""
    if report is None or link is None or link < (MAJOR, UPDATE_MINOR):
        return None
    if link < (MAJOR, CHANNELS_MINOR):
        install = None if report.install is None else replace(report.install, waiting_for=None)
        report = replace(report, channels=None, install=install)
    return report.fields()


def takes_requests(device: Device, link: tuple[int, int] | None) -> bool:
    """Whether ``device`` takes its owner's update requests, by ``link``: that of its latest
    session when the cloud relays one, or ``given_by``'s when the app API names them in
    ``actions``. It is of the cloud link 3.9 or later, which carries them, and the device
    updates itself, which its ``update`` says (Update requests; the app API 1.23, Reading a
    home's devices: actions)."""
    return link is not None and link >= (MAJOR, CHANNELS_MINOR) and device.update is not None


def takes_drop_ins(device: Device) -> bool:
    """Whether ``device`` takes Drop Ins, and its owner's changes of their setting: its latest
    session is of the cloud link 3.15 or later, and its latest hello carries ``drop_in``
    (Drop In; the app API 1.23, Reading a home's devices: drop_in)."""
    return (
        device.session_link is not None
        and device.session_link >= (MAJOR, DROP_IN_MINOR)
        and device.drop_in is not None
    )


def opens_setup(device: Device) -> bool:
    """Whether ``device`` opens set-up on request: its latest session is of the cloud link
    3.16 or later, and its latest hello carries ``setup`` (Opening set-up; the app API 1.23,
    Reading a home's devices: setup)."""
    return (
        device.session_link is not None
        and device.session_link >= (MAJOR, SETUP_MINOR)
        and device.setup is not None
    )


def required(allowed: Allowed, link: tuple[int, int] | None, description: Description) -> bool:
    """Whether the cloud would refuse a hello of the cloud link ``link``, major and minor, from
    a device that ``description`` describes, under ``allowed``: one of a major that it no
    longer speaks, or whose version or software is below the lowest that it allows (Update
    required). A hello kept before the cloud link 3.8, whose version is unknown, is judged by
    its software alone."""
    if link is not None:
        major, minor = link
        if major != MAJOR or not allowed.allows_link(major, minor):
            return True
    return not allowed.allows_software(description.kind, description.model, description.software)


def cloud_hello(
    session: UUID,
    minor: int,
    now: datetime,
    ping_interval: float,
    received: int | None = None,
    choices: Kept | None = None,
    *,
    conversations: bool,
) -> dict[str, Any]:
    """The cloud's hello in the session ``session`` of version ``minor``: a new one, or one
    resumed after the device's message ``received``. It gives the device back its owner's
    ``choices`` of its updates, if there are any, in a session of 3.12 or later, and no Drop In
    setting, since 3.18 (Drop In). The cloud holds ``conversations`` with the device in a
    session of any version if the device's hello holds them, and subscribes to no event: a
    resumed session keeps them as they were, as a resuming hello that changes the device's
    term gets a new session (The session, hello)."""
    given: dict[str, Any] = {}
    if choices is not None and minor >= CHOICES_MINOR and (update := choices.update.fields()):
        given["update"] = update
    said: dict[str, Any] = {
        "type": "hello",
        "protocol": f"{MAJOR}.{minor}",
        "session": str(session),
        "resumed": received is not None,
    }
    if received is not None:
        said["received"] = received
    return {
        **said,
        "time": instant(now),
        "ping_interval": ping_interval,
        # Those that a device asks for, since 3.0, and Drop Ins, since 3.15
        # (docs/decisions/0031-conversations.md).
        "conversations": conversations,
        "events": [],
        **({"choices": given} if given else {}),
    }


def instant(moment: datetime) -> str:
    """``moment`` in RFC 3339 and UTC, to the millisecond (Messages, Values)."""
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def bye(reason: Bye, message: str | None = None) -> dict[str, Any]:
    """A bye, with a ``message`` for the device's logs if there is one (The session, bye)."""
    said = {"type": "bye", "reason": str(reason)}
    return said if message is None else {**said, "message": message[:MAX_BYE]}


def error(reply_to: int, code: Code, text: str, retry_after: float | None = None) -> dict[str, Any]:
    """An error about the device's message ``reply_to``, to number and send, with the seconds
    before the device may try again, if the cloud knows them (Errors): a day at most, past which
    it asks again and is told anew."""
    said = {"type": "error", "reply_to": reply_to, "code": str(code), "message": text[:MAX_ERROR]}
    return said if retry_after is None else {**said, "retry_after": min(retry_after, MAX_SECONDS)}


def conversation_start(reply_to: int, conversation: UUID, url: str, token: str) -> dict[str, Any]:
    """The cloud's answer to the device's conversation.request ``reply_to``, to number and
    send: the conversation that it asked for, to which it listens, in the LiveKit room that
    ``url`` and ``token`` reach (Conversations, Opening one)."""
    return {
        "type": CONVERSATION_START,
        "reply_to": reply_to,
        "conversation": str(conversation),
        "listen": True,
        "media": {LIVEKIT: {"url": url, "token": token}},
    }

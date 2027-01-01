# SPDX-License-Identifier: MIT
"""A control channel's session, and a replica's checks of the sessions it holds, against
ports of the tests' own: what timing decides elsewhere, such as an end that comes while a
session starts, happens here when a test says (docs/decisions/0011-control-channels.md)."""

import asyncio
import contextlib
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from conversations import Conversations
from examples import unaccounted
from link import DEEP, hello
from lowests import Lowests
from records import Held, Records
from releases import Releases, example

from ai_cloud.devices.domain.conversations import Opened, Refused, Requested
from ai_cloud.devices.domain.errors import (
    DeviceTimedOut,
    RateLimited,
    Unauthenticated,
    Unavailable,
)
from ai_cloud.devices.domain.link import (
    CONVERSATION_START,
    DROP_IN_MINOR,
    MINOR,
    NOT_FIRST,
    NOTICED,
    SETUP_MINOR,
    Claim,
    Closed,
    Code,
    Record,
)
from ai_cloud.devices.domain.model import (
    Carried,
    Choices,
    Description,
    Device,
    Kept,
    Opening,
    Reported,
    TokenHolder,
    UpdateReport,
)
from ai_cloud.devices.domain.model import Held as HeldConversation
from ai_cloud.devices.domain.requests import (
    INSTALL,
    Answered,
    ConversationStart,
    DeviceRequest,
    Relayed,
    Replied,
    Reply,
)
from ai_cloud.devices.service.links import RECONNECT, TAKEN_OVER, Links
from ai_cloud.devices.settings import LinkSettings
from ai_cloud.shared import rates
from ai_cloud.shared.protocols import platform_dir
from ai_cloud.shared.rates import RatesUnavailable

pytestmark = pytest.mark.anyio

REGISTERED = datetime(2026, 11, 11, tzinfo=UTC)
HOME = uuid.uuid7()
SETTINGS = LinkSettings(
    hello_timeout=5,
    ping_interval=20,
    rate=1000,
    burst=1000,
    backlog=10,
    text_rate=10_000_000,
    text_burst=1 << 20,
    connect_rate=1000,
    connect_burst=1000,
    check_interval=20,
    presence_ttl=60,
    close_timeout=1,
    resume_window=120,
    replay=1000,
    takeover_timeout=2,
    # None, so that each test hears only what it is about: those of the catalogue take some.
    capabilities=0,
    capability_text=8192,
)


class Channel:
    """A connection whose device's frames the test gives, one at a time."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[str | bytes | Closed] = asyncio.Queue()
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.closed: int | None = None

    async def receive(self) -> str | bytes | Closed:
        return await self.frames.get()

    async def send(self, text: str) -> None:
        if self.closed is None:
            self.sent.put_nowait(json.loads(text))

    async def close(self, code: int) -> None:
        if self.closed is None:
            self.closed = code

    def say(self, message: dict[str, Any] | str | bytes) -> None:
        self.frames.put_nowait(message if isinstance(message, str | bytes) else json.dumps(message))

    def gone(self, code: int | None = None) -> None:
        """The connection closes, with ``code`` if its close frame said one."""
        self.frames.put_nowait(Closed(code))

    async def hear(self) -> dict[str, Any]:
        async with asyncio.timeout(5):
            return await self.sent.get()


async def nothing() -> None:
    pass


class Store:
    """The registry: the devices it holds, under their registration, in ``HOME``. As a change
    elsewhere would, ``describing`` runs while a hello is kept, ``holding`` while a home's
    lock is waited for, ``removing`` as a device is removed, before the registry holds it no
    more, and ``reporting`` as a device's updates are kept, which ``reports`` has, and
    ``described`` those of its hellos; ``drop_ins`` has what each report or hello gives of the
    Drop In setting, ``allowed`` of the allowed classes and ``setups`` of whether set-up is
    open. ``chosen`` has each device's owner's choices of its updates, as the reports give
    them, and ``sessions`` the version of each session kept, with what it carries of the
    reports, which the registry forgets the rest of, and the owner's update choices with
    them before 3.8 (keep_session). ``catalogues`` has what each catalogue kept offers, and
    ``listing`` runs as one is kept."""

    def __init__(self) -> None:
        self.held: dict[UUID, datetime] = {}
        self.describing: Callable[[], None] = lambda: None
        self.holding: Callable[[], Awaitable[None]] = nothing
        self.removing: Callable[[], Awaitable[None]] = nothing
        self.reporting: Callable[[], Awaitable[None]] = nothing
        self.homes_held: list[UUID] = []
        self.reports: list[UpdateReport] = []
        self.described: list[UpdateReport | None] = []
        self.chosen: dict[UUID, Choices] = {}
        self.drop_ins: list[bool | None] = []
        self.allowed: list[tuple[str, ...] | None] = []
        self.setups: list[bool | None] = []
        self.sessions: list[tuple[tuple[int, int], Carried]] = []
        self.listing: Callable[[], Awaitable[None]] = nothing
        self.catalogues: list[Sequence[dict[str, Any]]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Store]:
        yield self

    async def describe(
        self,
        device_id: UUID,
        registered: datetime,
        _: Description,
        __: tuple[int, int],
        reported: Reported,
    ) -> Kept | None:
        self.describing()
        if self.held.get(device_id) != registered:
            return None
        self.described.append(reported.update)
        self.drop_ins.append(reported.drop_in)
        self.allowed.append(reported.allowed_classes)
        self.setups.append(reported.setup)
        self._choose(device_id, reported)
        return Kept(self.chosen.get(device_id, Choices()))

    def _choose(self, device_id: UUID, reported: Reported) -> None:
        if (update := reported.update) is not None:
            before = self.chosen.get(device_id, Choices())
            self.chosen[device_id] = dataclasses.replace(before, **update.chosen().fields())

    async def report(self, device_id: UUID, registered: datetime, reported: Reported) -> bool:
        assert reported != Reported(), "a report holds at least one part"
        await self.reporting()
        if reported.update is not None:
            self.reports.append(reported.update)
        if reported.drop_in is not None:
            self.drop_ins.append(reported.drop_in)
        if reported.allowed_classes is not None:
            self.allowed.append(reported.allowed_classes)
        if reported.setup is not None:
            self.setups.append(reported.setup)
        self._choose(device_id, reported)
        return self.held.get(device_id) == registered

    async def keep_session(
        self, device_id: UUID, registered: datetime, link: tuple[int, int], carried: Carried
    ) -> None:
        if self.held.get(device_id) != registered:
            return
        self.sessions.append((link, carried))
        if not carried.update:
            self.chosen.pop(device_id, None)

    async def keep_capabilities(
        self, device_id: UUID, registered: datetime, definitions: Sequence[dict[str, Any]]
    ) -> None:
        await self.listing()
        assert self.held[device_id] == registered
        self.catalogues.append(definitions)

    async def registrations(self, device_ids: Collection[UUID]) -> dict[UUID, datetime]:
        return {each: self.held[each] for each in device_ids if each in self.held}

    async def hold_home(self, home_id: UUID) -> None:
        await self.holding()
        self.homes_held.append(home_id)

    async def device(self, device_id: UUID) -> Device | None:
        if device_id not in self.held:
            return None
        return Device(device_id, HOME, self.held[device_id], None, None, 1)

    async def remove_device(self, home_id: UUID, device_id: UUID) -> bool:
        await self.removing()
        return home_id == HOME and self.held.pop(device_id, None) is not None


class Presence:
    def __init__(self) -> None:
        self.newest: dict[UUID, UUID] = {}
        self.left: list[UUID] = []

    async def arrive(self, device_id: UUID, connection: UUID) -> UUID | None:
        replaced, self.newest[device_id] = self.newest.get(device_id), connection
        return replaced

    async def keep(self, held: Sequence[tuple[UUID, UUID]]) -> set[tuple[UUID, UUID]]:
        replaced = set()
        for device_id, connection in held:
            if self.newest.setdefault(device_id, connection) != connection:
                replaced.add((device_id, connection))
        return replaced

    async def leave(self, device_id: UUID, connection: UUID) -> None:
        self.left.append(connection)
        if self.newest.get(device_id) == connection:
            del self.newest[device_id]


class Rate:
    """How often each device may connect: as often as it likes, but for those in ``waits``,
    which wait as long as it says. ``asked`` names each device asked of."""

    def __init__(self) -> None:
        self.waits: dict[str, float] = {}
        self.asked: list[str] = []

    async def wait(self, subject: str) -> float:
        self.asked.append(subject)
        return self.waits.get(subject, 0)


class Hints:
    """``publishing`` runs as a hint is sent: as this replica would hear it, for one."""

    def __init__(self) -> None:
        self.publishing: Callable[[], Awaitable[None]] = nothing

    async def publish(self, device_ids: Collection[UUID]) -> None:
        await self.publishing()

    async def listen(self) -> AsyncIterator[UUID]:
        await asyncio.Event().wait()
        yield uuid.uuid7()


class Bus:
    """Hints that reach at once every replica that listens."""

    def __init__(self) -> None:
        self.listening: list[asyncio.Queue[UUID]] = []

    async def publish(self, device_ids: Collection[UUID]) -> None:
        for heard in self.listening:
            for device_id in device_ids:
                heard.put_nowait(device_id)

    def listen(self) -> AsyncIterator[UUID]:
        heard: asyncio.Queue[UUID] = asyncio.Queue()
        self.listening.append(heard)

        async def hearing() -> AsyncIterator[UUID]:
            while True:
                yield await heard.get()

        return hearing()


def links(
    store: Store,
    presence: Presence | None = None,
    hints: Hints | Bus | None = None,
    *,
    records: Records | None = None,
    lowests: Lowests | None = None,
    releases: Any = None,
    relay: Relay | None = None,
    conversations: Conversations | None = None,
    answer_timeout: float = 5,
    **changes: Any,
) -> Links:
    settings = SETTINGS.model_copy(update=changes)
    return Links(
        settings=settings,
        leeway=30,
        tokens=None,  # type: ignore[arg-type]  # no handshake here
        store=store,  # type: ignore[arg-type]
        presence=presence or Presence(),
        sessions=records or Records(),
        hints=hints or Hints(),  # type: ignore[arg-type]
        connection_rate=Rate(),
        lowests=lowests or Lowests(),
        releases=releases or Releases(),
        relay=relay or Relay(),
        conversations=conversations or Conversations(),
        answer_timeout=answer_timeout,
    )


def held(store: Store) -> Opening:
    device_id = uuid.uuid7()
    store.held[device_id] = REGISTERED
    return Opening(device_id, HOME, REGISTERED)


async def started(replica: Links, opening: Opening, channel: Channel) -> asyncio.Task[None]:
    """Serve ``channel``, and wait for the cloud's hello."""
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(hello())
    assert (await channel.hear())["type"] == "hello"
    return serving


async def test_device_changed_changes_what_the_session_knows_of_the_device() -> None:
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    [session] = replica._held()
    assert session.hello is not None
    assert session.hello.languages == ("vi", "en")
    channel.say({"type": "device.changed", "seq": 1, "languages": ["en", "vi"]})
    channel.say({"type": "device.changed", "seq": 2, "time_zone": "Europe/Paris"})
    channel.say({"type": "device.changed", "seq": 3, "allowed_classes": ["informational"]})
    async with asyncio.timeout(5):
        while session.hello.allowed_classes != ("informational",):
            await asyncio.sleep(0.01)
    # Handled, and so received.
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 3}
    assert session.hello.languages == ("en", "vi")
    assert session.hello.time_zone == "Europe/Paris"
    channel.gone()
    await serving


async def test_drops_are_told_once_each_time_the_backlog_overflows() -> None:
    store = Store()
    replica = links(store, backlog=1)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    # They come at once: the first waits its turn, and the backlog is full for the others.
    # Each that is handled gets its error, for it changes nothing.
    for seq in range(1, 6):
        channel.say({"type": "device.changed", "seq": seq})
    told = [await channel.hear() for _ in range(2)]
    assert [(each["code"], each["reply_to"]) for each in told] == [
        ("rate_limited", 2),
        ("invalid_message", 1),
    ]
    # The backlog emptied: the next overflow is told too.
    for seq in range(6, 10):
        channel.say({"type": "device.changed", "seq": seq})
    told = [await channel.hear() for _ in range(2)]
    assert [(each["code"], each["reply_to"]) for each in told] == [
        ("rate_limited", 7),
        ("invalid_message", 6),
    ]
    channel.gone()
    await serving


@pytest.mark.parametrize(
    ("ending", "said", "code"), [(RECONNECT, None, 1012), ("revoked", "revoked", 1000)]
)
async def test_an_end_that_comes_while_a_session_starts_ends_it(
    ending: str, said: str | None, code: int
) -> None:
    store = Store()
    replica = links(store)
    channel = Channel()
    opening = held(store)
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    store.describing = lambda: [session.end(ending) for session in replica._held()]
    channel.say(hello())
    if said is not None:
        assert await channel.hear() == {"type": "bye", "reason": said}
    await serving
    assert channel.sent.empty()
    assert channel.closed == code


async def test_a_session_that_has_not_said_hello_is_not_taken_for_replaced() -> None:
    store, presence = Store(), Presence()
    replica = links(store, presence)
    opening = held(store)
    # Its device's older connection, elsewhere.
    presence.newest[opening.device_id] = uuid.uuid7()
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert len(replica._held()) == 1  # held, before its hello
    await replica._check(replica._held())
    channel.say(hello())
    assert (await channel.hear())["type"] == "hello"
    channel.gone()
    await serving


async def test_a_check_forgets_again_the_presence_of_a_connection_that_closed_meanwhile() -> None:
    store, presence = Store(), Presence()
    replica = links(store, presence)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    [session] = replica._held()
    # The connection closes while a check, which took it, keeps its presence.
    channel.gone()
    await serving
    assert session.finished
    presence.newest[session.device_id] = session.connection  # noted again by the check
    await replica._check([session])
    assert session.device_id not in presence.newest


async def test_messages_are_handled_at_the_rate_the_cloud_takes() -> None:
    store = Store()
    replica = links(store, rate=5, burst=1)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    for seq in range(1, 4):
        channel.say({"type": "device.changed", "seq": seq})
    started_at = asyncio.get_running_loop().time()
    for _ in range(3):
        assert (await channel.hear())["code"] == "invalid_message"
    # One at once, then one each fifth of a second.
    assert asyncio.get_running_loop().time() - started_at >= 0.35
    channel.gone()
    await serving


class Deaf(Channel):
    """A connection whose device reads nothing: what the cloud sends waits for ever, its
    close too, as uvicorn's wait while the device's window is full."""

    async def send(self, text: str) -> None:
        await asyncio.Event().wait()

    async def close(self, code: int) -> None:
        self.closed = code
        await asyncio.Event().wait()


async def test_a_session_whose_device_reads_nothing_ends(caplog: pytest.LogCaptureFixture) -> None:
    """It stalls after three ping intervals, as silence ends one (Staying connected), and is
    kept for the device to resume (Resuming a session). Given up, its connection is closed
    without a close, which would wait as long as close_timeout."""
    store, records = Store(), Records()
    replica = links(store, records=records, ping_interval=0.1, close_timeout=30)
    channel = Deaf()
    opening = held(store)
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    started_at = asyncio.get_running_loop().time()
    channel.say(hello())
    # It keeps sending, so that it is not silent: it only takes nothing.
    async with asyncio.timeout(5):
        while not serving.done():
            channel.say({"type": "ping", "received": 0})
            await asyncio.sleep(0.02)
    await serving
    # Three intervals from the first send that could not leave, the hello's answer: not two.
    assert asyncio.get_running_loop().time() - started_at >= 0.25
    assert channel.closed is None
    assert replica._held() == []
    [closed] = [
        each for each in caplog.records if each.getMessage() == "a device's control channel closed"
    ]
    assert closed.ended == "stalled"  # type: ignore[attr-defined]
    assert records.held[opening.device_id].owner is None


async def test_pings_count_against_the_rate() -> None:
    store = Store()
    replica = links(store, rate=5, burst=1)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    started_at = asyncio.get_running_loop().time()
    for _ in range(3):
        channel.say({"type": "ping", "received": 0})
    for _ in range(3):
        assert (await channel.hear())["type"] == "pong"
    assert asyncio.get_running_loop().time() - started_at >= 0.35
    channel.gone()
    await serving


def closed_as(caplog: pytest.LogCaptureFixture) -> list[str]:
    """How each session that the test served ended, as the cloud logs it."""
    return [
        each.ended  # type: ignore[attr-defined]
        for each in caplog.records
        if each.getMessage() == "a device's control channel closed"
    ]


async def ends_unanswered(channel: Channel, serving: asyncio.Task[None]) -> str:
    """Wait for the session to end over a frame that it cannot answer; what its bye says."""
    bye = await channel.hear()
    assert (bye["type"], bye["reason"]) == ("bye", "invalid_message")
    await serving
    assert channel.closed == 1000
    return bye["message"]


def device_twice(first: str) -> str:
    """A hello whose ``device`` comes twice: ``first``, then one that passes. Python's reader
    keeps the last, and would drop the first unread."""
    return json.dumps(hello()).replace('"device": ', f'"device": {first}, "device": ', 1)


# Frames that a session cannot answer, whenever they come: each ends it (Messages, Validation).
NOT_HELD = "not JSON that every side can hold: "
DEEPER = NOT_HELD + "its arrays and objects nest deeper than the cloud reads"
UNHELD = NOT_HELD + "it holds U+0000 or a lone surrogate, which no side holds"
REPEATED = NOT_HELD + "an object repeats a name"
NO_TYPE = "no type that is text"
NO_NUMBER = "a numbered type without its number"
UNANSWERABLE = [
    pytest.param(b'{"type": "ping", "received": 0}', "a binary frame", id="binary"),
    pytest.param("not JSON", NOT_HELD + "it is not JSON", id="no JSON"),
    pytest.param(DEEP, DEEPER, id="nested past Python's reader"),
    pytest.param("[" * 65 + "]" * 65, DEEPER, id="nested past the protocols' depth"),
    pytest.param('{"type": "ping", "received": 0, "received": 1}', REPEATED, id="a repeated name"),
    pytest.param(
        '{"type": "ping", "received": 0, "x": 1e400}',
        NOT_HELD + "a number is past a double's range",
        id="a number past a double",
    ),
    pytest.param(
        '{"type": "ping", "received": 0, "x": NaN}',
        NOT_HELD + "a number is not finite",
        id="NaN",
    ),
    pytest.param(json.dumps({"type": "ping", "received": 0, "x": chr(0)}), UNHELD, id="U+0000"),
    pytest.param(
        json.dumps({"type": "ping", "received": 0, chr(0xD800): 1}),
        UNHELD,
        id="a lone surrogate in a name",
    ),
    pytest.param('[{"type": "ping", "received": 0}]', "not a JSON object", id="no object"),
    pytest.param('{"received": 0}', NO_TYPE, id="no type"),
    pytest.param('{"type": ["ping"], "received": 0}', NO_TYPE, id="a type that is no text"),
    pytest.param('{"type": null, "seq": 1}', NO_TYPE, id="a type that is null"),
    pytest.param('{"type": "device.changed", "languages": ["en"]}', NO_NUMBER, id="no number"),
    pytest.param(
        '{"type": "device.changed", "seq": "1", "languages": ["en"]}',
        NO_NUMBER,
        id="a number in text",
    ),
    pytest.param(
        '{"type": "device.changed", "seq": true, "languages": ["en"]}',
        NO_NUMBER,
        id="a number that is true",
    ),
    pytest.param(
        '{"type": "device.changed", "seq": 0, "languages": ["en"]}', NO_NUMBER, id="the number 0"
    ),
    pytest.param(
        '{"type": "device.changed", "seq": 1.5, "languages": ["en"]}',
        NO_NUMBER,
        id="a number with a fraction",
    ),
    pytest.param(
        '{"type": "device.changed", "seq": 9007199254740992, "languages": ["en"]}',
        NO_NUMBER,
        id="a number past the largest",
    ),
    # Which rule fails, and where: the schema's words, which name no value.
    pytest.param('{"type": "ping"}', "ping: ", id="a ping that fails"),
    pytest.param('{"type": "pong", "seq": 0}', "pong: ", id="a pong that fails"),
    pytest.param('{"type": "reconnect", "seq": "1"}', "reconnect: ", id="a reconnect that fails"),
]


@pytest.mark.parametrize(
    ("first", "said"),
    [
        *UNANSWERABLE,
        pytest.param(json.dumps(hello(languages=[])), "hello: ", id="a hello that fails"),
        pytest.param(json.dumps(hello(protocol="3")), "hello: ", id="a hello without its minor"),
        # Items that jsonschema's uniqueItems would compare as deep as they nest.
        pytest.param(
            json.dumps(hello(languages=[json.loads("[" * 400 + "]" * 400)] * 2)),
            DEEPER,
            id="nested items to compare",
        ),
        pytest.param(
            device_twice('{"kind": "robot", "model": "m", "software": "\\u0000"}'),
            REPEATED,
            id="U+0000 in a device repeated",
        ),
        pytest.param(device_twice("[" * 200 + "]" * 200), DEEPER, id="nested in a device repeated"),
    ],
)
async def test_a_first_frame_the_cloud_cannot_answer_ends_the_session(
    first: str | bytes, said: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store()
    channel = Channel()
    serving = asyncio.create_task(links(store).serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(first)
    why = await ends_unanswered(channel, serving)
    assert why.startswith(said)
    assert len(why) <= 256
    assert closed_as(caplog) == ["invalid_message"]


@pytest.mark.parametrize(
    "first",
    [
        {"type": "ping", "received": 0},
        {"type": "pong"},
        {"type": "device.changed", "seq": 1, "languages": ["en"]},
        # Numbered, it is answerable: but the hello has not come.
        {"type": "device.changed", "seq": 1},
        {"type": "something.new", "seq": 1},
    ],
)
async def test_a_first_message_that_is_no_hello_is_told(first: dict[str, Any]) -> None:
    store = Store()
    channel = Channel()
    serving = asyncio.create_task(links(store).serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(first)
    # Said at once, without waiting for hello_timeout (hello, since 3.3).
    async with asyncio.timeout(1):
        said = await channel.hear()
    assert said == {"type": "bye", "reason": "no_hello", "message": NOT_FIRST}
    await serving
    assert channel.closed == 1000


async def test_the_first_message_example_runs_as_it_says() -> None:
    """The cloud link's example of a first message that is not a hello (hello, since 3.3)."""
    example = json.loads(
        (platform_dir() / "cloud" / "examples" / "first-message.json").read_text(encoding="utf-8")
    )
    store = Store()
    channel = Channel()
    serving = asyncio.create_task(links(store).serve(channel, held(store)))  # type: ignore[arg-type]
    steps = [step for step in example["messages"] if "from" in step]
    assert [step["from"] for step in steps] == ["device", "cloud"]
    channel.say(steps[0]["message"])
    assert await channel.hear() == steps[1]["message"]
    await serving
    assert channel.closed == 1000


async def test_the_errors_example_runs_as_it_says(caplog: pytest.LogCaptureFixture) -> None:
    """The cloud link's example of what the cloud cannot take: a message that it can answer
    gets an error, and the session goes on; a frame that it cannot answer ends it (Validation,
    examples/errors.json). The example gives the device's two messages in its notes."""
    run = Example("errors.json")
    store = Store()
    channel = Channel()
    serving, said = await opened(links(store), held(store), channel, run.device(0))
    run.check(said, 1)
    zone = "Asia/Ho_Chi_Minh"
    # "a device.changed numbered 1, gives its time zone as a number".
    channel.say({"type": "device.changed", "seq": 1, "time_zone": 7})
    error = await channel.hear()
    # A message's words are for logs, the cloud's own (Errors): the rest is the example's.
    run.check(error | {"message": run.cloud(2)["message"]}, 2)
    assert "7" not in error["message"]
    # "a device.changed numbered 2, holds U+0000 in its time zone".
    channel.say({"type": "device.changed", "seq": 2, "time_zone": zone[:7] + chr(0) + zone[7:]})
    bye = await channel.hear()
    run.check(bye | {"message": run.cloud(3)["message"]}, 3)
    assert bye["message"] == UNHELD
    await serving
    assert channel.closed == 1000
    assert closed_as(caplog) == ["invalid_message"]
    assert store.reports == []


async def test_a_hello_that_holds_u0000_is_told_why(caplog: pytest.LogCaptureFixture) -> None:
    """No side holds U+0000, nor does PostgreSQL's text: the session ends before the cloud
    keeps anything of it, and its bye says why, naming no value (SEC-5)."""
    store = Store()
    described: list[None] = []
    store.describing = lambda: described.append(None)
    channel = Channel()
    serving = asyncio.create_task(links(store).serve(channel, held(store)))  # type: ignore[arg-type]
    software = "0.4.0" + chr(0) + "secret"
    channel.say(hello(device={"kind": "robot", "model": "concept-v0", "software": software}))
    assert await ends_unanswered(channel, serving) == UNHELD
    assert described == []
    assert closed_as(caplog) == ["invalid_message"]
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    ("frame", "said"),
    [*UNANSWERABLE, pytest.param('{"type": "hello"}', "hello: ", id="a hello that fails")],
)
async def test_a_frame_the_cloud_cannot_answer_ends_the_session(
    frame: str | bytes, said: str, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say(frame)
    why = await ends_unanswered(channel, serving)
    assert why.startswith(said)
    assert len(why) <= 256
    assert closed_as(caplog) == ["invalid_message"]


async def test_a_numbered_message_that_fails_gets_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It has a number to answer, and the session goes on (REL-4)."""
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say(
        {"type": "device.changed", "seq": 1, "languages": [json.loads("[" * 60 + "]" * 60)] * 2}
    )
    error = await channel.hear()
    assert (error["reply_to"], error["code"]) == (1, "invalid_message")
    # A type longer than the protocol allows fails before the cloud would log it.
    channel.say({"type": "x" * 65, "seq": 2})
    error = await channel.hear()
    assert (error["reply_to"], error["code"]) == (2, "invalid_message")
    channel.say({"type": "ping", "received": 2})
    assert await channel.hear() == {"type": "pong", "received": 2}
    assert not [each for each in caplog.records if each.getMessage().startswith("a device sent")]
    channel.gone()
    await serving


async def test_a_number_whose_fraction_is_zero_is_the_integer() -> None:
    """JSON Schema's integer is a number without a fraction, however it is written."""
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say('{"type": "device.changed", "seq": 1.0, "languages": ["en"]}')
    # The same number: a duplicate.
    channel.say('{"type": "device.changed", "seq": 1, "languages": ["en"]}')
    channel.say('{"type": "device.changed", "seq": 2e0}')
    error = await channel.hear()
    assert (error["reply_to"], error["code"]) == (2, "invalid_message")
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 2}
    channel.gone()
    await serving


def changed(seq: int, depth: int) -> str:
    """A device.changed that nests ``depth`` deep, its own object included."""
    languages = "[" * (depth - 1) + '"en"' + "]" * (depth - 1)
    return f'{{"type": "device.changed", "seq": {seq}, "languages": {languages}}}'


async def test_a_message_nests_as_deep_as_the_protocols_say() -> None:
    """64 levels, counting the message's own object (ai-platform's ADR-0014, decision 3)."""
    store = Store()
    channel = Channel()
    serving = await started(links(store), held(store), channel)
    channel.say(changed(1, 2))
    channel.say(changed(2, 64))
    # Read, and failing the schema: numbered, so answered.
    error = await channel.hear()
    assert (error["reply_to"], error["code"]) == (2, "invalid_message")
    channel.say(changed(3, 65))
    assert await ends_unanswered(channel, serving) == DEEPER


async def test_what_a_session_ignores_is_logged_a_bounded_number_of_times(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store()
    replica = links(store, backlog=100)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    [session] = replica._held()
    # Each a type the cloud does not take, valid as a newer minor version's would be.
    for seq in range(1, 51):
        channel.say({"type": f"something.new{seq}", "seq": seq})
    # What the cloud sends, and a hello that came already.
    for seq in range(51, 101):
        channel.say({"type": "pong", "received": seq})
        channel.say({"type": "reconnect"})
        channel.say(hello())
    channel.say({"type": "device.changed", "seq": 51})
    assert (await channel.hear())["reply_to"] == 51  # after all the others
    noted = [each for each in caplog.records if each.getMessage().startswith("a device sent")]
    # Once each: the first type the cloud does not take, a pong, a reconnect and a hello.
    assert len(noted) == 4
    assert [each.type for each in noted if hasattr(each, "type")] == ["something.new1"]
    assert len(session._noted) == 4
    channel.gone()
    await serving


@pytest.mark.parametrize(
    ("code", "ended"), [(None, "closed"), (1000, "closed"), (1001, "closed"), (1009, "too_big")]
)
@pytest.mark.parametrize("hello_first", [False, True], ids=["before the hello", "in the session"])
async def test_a_session_ends_as_its_connection_closed(
    code: int | None, ended: str, hello_first: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A message too large closes the connection with 1009, whichever side received it: the
    session ends, as it would with invalid_message, though no bye can follow (Messages,
    Sizes)."""
    store = Store()
    replica = links(store)
    channel = Channel()
    if hello_first:
        serving = await started(replica, held(store), channel)
    else:
        serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.gone(code)
    await serving
    assert channel.sent.empty()
    assert closed_as(caplog) == [ended]


# Leaving the home (leave, since 3.2).


async def test_the_leave_example_runs_as_it_says(caplog: pytest.LogCaptureFixture) -> None:
    """The cloud link's example of a leave: the first removal fails, and the second answers
    bye left, once the registry holds the device no more."""
    example = json.loads(
        (platform_dir() / "cloud" / "examples" / "leave.json").read_text(encoding="utf-8")
    )
    store = Store()
    failures = iter([RuntimeError("for the test")])

    async def removing() -> None:
        if (failure := next(failures, None)) is not None:
            raise failure

    store.removing = removing
    replica = links(store)
    channel = Channel()
    opening = held(store)
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    for step in example["messages"]:
        if step.get("from") == "device":
            channel.say(step["message"])
        elif step.get("from") == "cloud":
            said = await channel.hear()
            if said["type"] == "hello":
                # Its session and its time are the cloud's own.
                said |= {key: step["message"][key] for key in ("session", "time")}
            else:
                # Only then: the registry holds the device no more.
                assert (opening.device_id in store.held) is (said["type"] != "bye")
            assert said == step["message"]
    await serving
    assert channel.closed == 1000
    assert store.homes_held == [HOME, HOME]
    assert closed_as(caplog) == ["left"]
    left = [each for each in caplog.records if each.getMessage() == "a device left its home"]
    assert [(each.home, each.device) for each in left] == [  # type: ignore[attr-defined]
        (str(HOME), str(opening.device_id))
    ]


async def test_a_leave_ends_its_session_with_left_though_its_hint_comes_first() -> None:
    """The removal's hint reaches this replica too, and its check finds the device gone,
    before the leave ends the session."""
    store, hints = Store(), Hints()
    replica = links(store, hints=hints)
    channel = Channel()
    opening = held(store)
    serving = await started(replica, opening, channel)
    hinted: list[int] = []

    async def heard() -> None:
        await replica._check(replica._held())
        hinted.append(1)

    hints.publishing = heard
    channel.say({"type": "leave", "seq": 1})
    assert await channel.hear() == {"type": "bye", "reason": "left"}
    await serving
    assert hinted == [1]
    assert opening.device_id not in store.held


@pytest.mark.parametrize(
    "meanwhile",
    [
        "removed in the app",
        "registered again",
        "registered again as the leave waits for its home",
        "gone with its home",
    ],
)
async def test_a_device_removed_meanwhile_is_told_revoked(meanwhile: str) -> None:
    """A removal in the app, or the home's deletion, came before the leave's: the device is
    out of its home all the same (leave), and a registration made since stays."""
    store, hints = Store(), Hints()
    replica = links(store, hints=hints)
    channel = Channel()
    opening = held(store)
    serving = await started(replica, opening, channel)
    hinted: list[int] = []

    async def heard() -> None:
        hinted.append(1)

    hints.publishing = heard
    if meanwhile == "removed in the app":
        del store.held[opening.device_id]
    elif meanwhile == "registered again":
        store.held[opening.device_id] = datetime(2026, 11, 12, tzinfo=UTC)
    elif meanwhile == "registered again as the leave waits for its home":
        # A removal and a registration, in the app, which held the home first: the leave
        # reads the device only once it holds the home, and finds another registration.

        async def registered() -> None:
            store.held[opening.device_id] = datetime(2026, 11, 12, tzinfo=UTC)

        store.holding = registered
    else:

        async def deleted() -> None:
            del store.held[opening.device_id]

        store.removing = deleted
    channel.say({"type": "leave", "seq": 1})
    assert await channel.hear() == {"type": "bye", "reason": "revoked"}
    await serving
    # Its removal was another's, and so was its hint.
    assert hinted == []
    if meanwhile.startswith("registered again"):
        assert store.held[opening.device_id] == datetime(2026, 11, 12, tzinfo=UTC)


async def test_a_leave_that_failed_leaves_the_session_to_its_checks() -> None:
    store = Store()

    async def failing() -> None:
        raise RuntimeError("for the test")

    store.removing = failing
    replica = links(store)
    channel = Channel()
    opening = held(store)
    serving = await started(replica, opening, channel)
    channel.say({"type": "leave", "seq": 1})
    error = await channel.hear()
    assert (error["reply_to"], error["code"]) == (1, "internal")
    # Removed in the app since: the next check ends the session.
    del store.held[opening.device_id]
    await replica._check(replica._held())
    assert await channel.hear() == {"type": "bye", "reason": "revoked"}
    await serving


async def test_what_comes_after_a_leave_is_not_handled() -> None:
    store = Store()
    removing, removed = asyncio.Event(), asyncio.Event()

    async def held_up() -> None:
        removing.set()
        await removed.wait()

    store.removing = held_up
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say({"type": "leave", "seq": 1})
    async with asyncio.timeout(5):
        await removing.wait()
    # Taken while the removal runs, and handled by nothing yet: the pong counts neither.
    channel.say({"type": "leave", "seq": 2})
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 0}
    removed.set()
    assert await channel.hear() == {"type": "bye", "reason": "left"}
    await serving
    assert store.homes_held == [HOME]


@pytest.mark.parametrize(
    ("protocol", "session"),
    [("3.9", "3.9"), ("3.10", "3.10"), (f"3.{MINOR + 1}", f"3.{MINOR}")],
)
async def test_a_session_s_version_is_the_lower_of_two_compared_as_numbers(
    protocol: str, session: str
) -> None:
    """3.10 follows 3.9 (The session, hello: protocol)."""
    store = Store()
    replica = links(store)
    channel = Channel()
    serving, answer = await opened(replica, held(store), channel, hello(protocol=protocol))
    assert answer["protocol"] == session
    channel.gone()
    await serving


async def test_a_session_of_3_1_ignores_leave(caplog: pytest.LogCaptureFixture) -> None:
    """A cloud of 3.1 ignores a type it does not know, and so does one of 3.2 in a session of
    3.1 (Messages, Unknown content)."""
    store = Store()
    replica = links(store)
    channel = Channel()
    opening = held(store)
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(hello(protocol="3.1"))
    assert (await channel.hear())["protocol"] == "3.1"
    channel.say({"type": "leave", "seq": 1})
    channel.say({"type": "device.changed", "seq": 2})
    # Answered after the leave was handled.
    assert (await channel.hear())["reply_to"] == 2
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 2}
    assert store.held[opening.device_id] == REGISTERED
    assert store.homes_held == []
    noted = [each for each in caplog.records if each.getMessage().startswith("a device sent")]
    assert [each.type for each in noted] == ["leave"]  # type: ignore[attr-defined]
    channel.gone()
    await serving


class Failing(Channel):
    """A connection whose frames cannot be read after ``good`` of them: the cloud's own
    failure, as a bug would be."""

    def __init__(self, good: int) -> None:
        super().__init__()
        self.good = good

    async def receive(self) -> str | bytes | Closed:
        if self.good == 0:
            raise RuntimeError("for the test")
        self.good -= 1
        return await super().receive()


@pytest.mark.parametrize("good", [0, 1], ids=["before the hello", "in the session"])
async def test_a_session_the_cloud_fails_ends_with_an_error(
    good: int, caplog: pytest.LogCaptureFixture
) -> None:
    store = Store()
    replica = links(store)
    channel = Failing(good)
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    if good:
        channel.say(hello())
        assert (await channel.hear())["type"] == "hello"
    assert await channel.hear() == {"type": "bye", "reason": "error"}
    await serving
    assert channel.closed == 1011
    assert replica._held() == []
    [failed] = [each for each in caplog.records if each.getMessage() == "a device's session failed"]
    assert failed.exc_info is not None


class FailingAndDeaf(Failing):
    """A failure, then a device that reads nothing, its close neither."""

    async def send(self, text: str) -> None:
        await asyncio.Event().wait()

    async def close(self, code: int) -> None:
        self.closed = code
        await asyncio.Event().wait()


class FailingAndGone(Failing):
    """A failure of the connection itself: nothing can be sent on it any more."""

    async def send(self, text: str) -> None:
        raise RuntimeError("for the test")


@pytest.mark.parametrize("failing", [FailingAndDeaf, FailingAndGone])
async def test_a_session_the_cloud_fails_ends_whatever_its_connection_does(
    failing: type[Failing],
) -> None:
    store = Store()
    replica = links(store, close_timeout=0.2)
    channel = failing(0)
    started_at = asyncio.get_running_loop().time()
    async with asyncio.timeout(2):
        await replica.serve(channel, held(store))  # type: ignore[arg-type]
    assert channel.closed == 1011
    assert replica._held() == []
    # Its bye and its close within one close_timeout together, not one each.
    assert asyncio.get_running_loop().time() - started_at < 0.3


class Deafened(Channel):
    """A connection whose device reads nothing once ``deaf`` is set, its close neither."""

    def __init__(self) -> None:
        super().__init__()
        self.deaf = False

    async def send(self, text: str) -> None:
        if self.deaf:
            await asyncio.Event().wait()
        await super().send(text)

    async def close(self, code: int) -> None:
        await super().close(code)
        if self.deaf:
            await asyncio.Event().wait()


class Unanswered(Records):
    """Records that Redis no longer answers once a session began, as when it is slow."""

    async def hand(self, record: Record, connection: UUID) -> Any:
        await asyncio.Event().wait()

    async def end(self, device_id: UUID, connection: UUID, session: UUID) -> None:
        await asyncio.Event().wait()


class Unleaving(Presence):
    """The presence, in a Redis that no longer answers its leave."""

    async def leave(self, device_id: UUID, connection: UUID) -> None:
        await asyncio.Event().wait()


@pytest.mark.parametrize("redis", ["answers", "slow"])
@pytest.mark.parametrize("in_hand", [False, True], ids=["idle", "in hand"])
async def test_a_session_that_ends_waits_one_close_timeout_for_a_device_that_reads_nothing(
    in_hand: bool, redis: str
) -> None:
    """The message in hand, giving the session up in Redis, the close and leaving its
    presence, together within one close_timeout, for uvicorn cuts the connection only once
    serve returns (ADR-0012, decision 2)."""
    store = Store()
    slow = redis == "slow"
    replica = links(
        store,
        Unleaving() if slow else Presence(),
        records=Unanswered() if slow else Records(),
        close_timeout=0.2,
    )
    channel = Deafened()
    serving = await started(replica, held(store), channel)
    [session] = replica._held()
    if in_hand:
        # Handled for longer than close_timeout: the session is torn.
        held_up = HeldUp(session)
        channel.say({"type": "device.changed", "seq": 1})
        async with asyncio.timeout(5):
            await held_up.handling.wait()
    channel.deaf = True
    started_at = asyncio.get_running_loop().time()
    session.end(RECONNECT)
    async with asyncio.timeout(2):
        await serving
    assert channel.closed == 1012
    # What it sent last and its close within one close_timeout together, not one each.
    assert asyncio.get_running_loop().time() - started_at < 0.3


def end_held(replica: Links, reason: str) -> None:
    for session in replica._held():
        session.end(reason)


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("no hello", 1000),
        ("bye first", 1000),
        ("another message first", 1000),
        ("a reconnect before the hello", 1012),
        ("an end before the hello", 1000),
        ("a reconnect as it starts", 1012),
        ("a device no longer registered", 1000),
    ],
)
async def test_an_end_before_the_session_is_carried_waits_one_close_timeout_too(
    case: str, code: int
) -> None:
    """A device that reads nothing, and says no hello or one that the cloud refuses, holds
    its connection no longer than one that the session ended."""
    store = Store()
    replica = links(store, hello_timeout=0.1, close_timeout=0.2)
    channel = Deaf()
    if case == "a device no longer registered":
        opening = Opening(uuid.uuid7(), HOME, REGISTERED)
    else:
        opening = held(store)
    started_at = asyncio.get_running_loop().time()
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    match case:
        case "bye first":
            channel.say({"type": "bye", "reason": "error"})
        case "another message first":
            channel.say({"type": "ping", "received": 0})
        case "a reconnect before the hello":
            end_held(replica, RECONNECT)
        case "an end before the hello":
            end_held(replica, "revoked")
        case "a reconnect as it starts":
            store.describing = lambda: end_held(replica, RECONNECT)
            channel.say(hello())
        case "a device no longer registered":
            channel.say(hello())
    async with asyncio.timeout(2):
        await serving
    assert channel.closed == code
    assert replica._held() == []
    # Its bye and its close within one close_timeout together, after the hello_timeout of a
    # hello that never came.
    waited = 0.1 if case == "no hello" else 0
    assert asyncio.get_running_loop().time() - started_at < waited + 0.3


class Unhurried:
    """The registry, read once the test lets it."""

    def __init__(self) -> None:
        self.go = asyncio.Event()
        self.reading = asyncio.Event()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Unhurried]:
        yield self

    async def device(self, device_id: UUID) -> Any:
        self.reading.set()
        await self.go.wait()
        return type("Device", (), {"id": device_id, "create_time": REGISTERED})


class Tokens:
    """Tokens that are their device's id, and are valid if they are one."""

    def authenticate(self, access_token: str) -> TokenHolder:
        try:
            device_id = uuid.UUID(access_token)
        except ValueError:
            raise Unauthenticated("the token is invalid") from None
        return TokenHolder(device_id, int(REGISTERED.timestamp()))


async def test_a_handshake_that_the_replica_goes_away_during_is_refused() -> None:
    store = Unhurried()
    replica = Links(
        settings=SETTINGS,
        leeway=30,
        tokens=Tokens(),  # type: ignore[arg-type]
        store=store,  # type: ignore[arg-type]
        presence=Presence(),
        sessions=Records(),
        hints=Hints(),  # type: ignore[arg-type]
        connection_rate=Rate(),
        lowests=Lowests(),
        releases=Releases(),
        relay=Relay(),
        conversations=Conversations(),
        answer_timeout=5,
    )
    opening = asyncio.create_task(replica.open(str(uuid.uuid7())))
    await store.reading.wait()
    await replica.going_away()
    store.go.set()
    with pytest.raises(Unavailable):
        await opening


class Counted(Tokens):
    """Tokens, of which ``authenticated`` counts those checked."""

    def __init__(self) -> None:
        self.authenticated = 0

    def authenticate(self, access_token: str) -> TokenHolder:
        self.authenticated += 1
        return super().authenticate(access_token)


def handshakes(store: Any, **changes: Any) -> tuple[Links, Counted, Rate]:
    """A replica, with ``changes`` to its settings, that checks handshakes against ``store``;
    its tokens and its devices' rate."""
    tokens, rate = Counted(), Rate()
    replica = Links(
        settings=SETTINGS.model_copy(update=changes),
        leeway=30,
        tokens=tokens,  # type: ignore[arg-type]
        store=store,
        presence=Presence(),
        sessions=Records(),
        hints=Hints(),  # type: ignore[arg-type]
        connection_rate=rate,
        lowests=Lowests(),
        releases=Releases(),
        relay=Relay(),
        conversations=Conversations(),
        answer_timeout=5,
    )
    return replica, tokens, rate


async def test_a_replica_takes_so_many_connections_then_says_when_to_try_again() -> None:
    store = Store()
    replica, tokens, rate = handshakes(store, connect_rate=0.5, connect_burst=2)
    opening = held(store)
    for _ in range(2):
        await replica.open(str(opening.device_id))
    with pytest.raises(Unavailable) as refused:
        await replica.open(str(opening.device_id))
    # Each came with a valid token, within its device's own rate.
    assert tokens.authenticated == 3
    assert len(rate.asked) == 3
    assert refused.value.retry_after is not None
    assert 1.9 < refused.value.retry_after <= 2


@pytest.mark.parametrize("access_token", [None, "not-a-token"])
async def test_attempts_without_a_valid_token_spend_nothing_the_cloud_counts(
    access_token: str | None,
) -> None:
    store = Store()
    replica, _, rate = handshakes(store, connect_rate=0.001, connect_burst=1)
    for _ in range(10):
        with pytest.raises(Unauthenticated):
            await replica.open(access_token)
    assert rate.asked == []
    # A device then connects as if none had come.
    await replica.open(str(held(store).device_id))


async def test_a_device_past_its_own_rate_spends_none_of_the_replicas() -> None:
    store = Store()
    replica, _, rate = handshakes(store, connect_rate=0.001, connect_burst=1)
    eager = str(uuid.uuid7())
    rate.waits[eager] = 5
    for _ in range(10):
        with pytest.raises(RateLimited):
            await replica.open(eager)
    await replica.open(str(held(store).device_id))


async def test_a_device_whose_count_cannot_be_read_is_refused_until_it_can() -> None:
    store = Unhurried()
    replica, _, rate = handshakes(store)

    async def unavailable(subject: str) -> float:
        raise RatesUnavailable("the rates cannot be counted now")

    rate.wait = unavailable  # type: ignore[method-assign]
    with pytest.raises(Unavailable) as refused:
        async with asyncio.timeout(5):
            await replica.open(str(uuid.uuid7()))
    # After its backoff, which no Retry-After overrides; and the registry was not read.
    assert refused.value.retry_after is None
    assert not store.reading.is_set()


async def test_a_device_that_connects_too_often_is_told_before_the_registry_is_read() -> None:
    store = Unhurried()
    replica, _, rate = handshakes(store)
    device_id = str(uuid.uuid7())
    rate.waits[device_id] = 7.5
    # The registry's read would wait for ever: refused before, the device does not.
    with pytest.raises(RateLimited) as refused:
        async with asyncio.timeout(5):
            await replica.open(device_id)
    assert refused.value.retry_after == 7.5
    # Counted for the device that the token names.
    assert rate.asked == [device_id]
    assert not store.reading.is_set()


def test_a_wait_is_told_in_whole_seconds_none_of_them_early() -> None:
    assert str(RateLimited(0.2)) == "over the rate: retry after 1 s"


async def test_what_a_device_sends_is_read_no_faster_than_its_text_rate() -> None:
    store = Store()
    replica = links(store, text_rate=100_000, text_burst=1000)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    pad = "a" * 50_000
    start = time.monotonic()
    for _ in range(3):
        channel.say({"type": "ping", "received": 0, "pad": pad})
    for _ in range(3):
        assert (await channel.hear())["type"] == "pong"
    # The first takes the full bucket and owes the rest of its length, as the second does
    # then: each owes half a second.
    assert time.monotonic() - start >= 0.9
    channel.gone()
    await serving


async def test_a_device_that_connects_again_finds_what_it_spent_spent() -> None:
    store = Store()
    replica = links(store, text_rate=100_000, text_burst=1000)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    # Its length past the burst is owed: 0.49 s.
    channel.say({"type": "ping", "received": 0, "pad": "a" * 50_000})
    assert (await channel.hear())["type"] == "pong"
    channel.gone()
    await serving
    # Its next connection's hello, as any message, waits for what the last one owes.
    start = time.monotonic()
    serving = await started(replica, opening, Channel())
    assert time.monotonic() - start >= 0.4
    serving.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await serving


async def test_a_budget_is_forgotten_once_whole_and_unused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(rates, "time", SimpleNamespace(monotonic=lambda: now[0]))
    replica = links(Store(), rate=10, burst=5)
    gone, connected = uuid.uuid7(), uuid.uuid7()
    for device_id in (gone, connected):
        await replica.budget(device_id).take("{}")
    replica._sessions[connected] = set()
    replica._sweep()
    # What one took is not made up yet: a new budget would forget it.
    assert set(replica._budgets) == {gone, connected}
    now[0] = 0.1
    replica._sweep()
    assert set(replica._budgets) == {connected}


async def test_a_replica_forgets_budgets_as_it_checks() -> None:
    replica = links(Store(), check_interval=0.01)
    replica.budget(uuid.uuid7())
    stop = asyncio.Event()
    running = asyncio.create_task(replica.run(stop))
    async with asyncio.timeout(5):
        while replica._budgets:
            await asyncio.sleep(0.01)
    stop.set()
    await running


async def test_a_session_that_begins_as_the_replica_goes_away_closes_before_its_hello() -> None:
    store = Store()
    replica = links(store)
    await replica.going_away()
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello())
    await serving
    # As one the replica held then: it closes, to be connected again, with nothing sent.
    assert channel.closed == 1012
    assert channel.sent.empty()
    assert replica._held() == []


class Leaving(Presence):
    """The presence, which forgets a connection once the test lets it."""

    def __init__(self) -> None:
        super().__init__()
        self.go = asyncio.Event()
        self.leaving = asyncio.Event()

    async def leave(self, device_id: UUID, connection: UUID) -> None:
        self.leaving.set()
        await self.go.wait()
        await super().leave(device_id, connection)


async def test_a_replica_that_stops_waits_for_its_sessions_to_forget_their_presence() -> None:
    store, presence = Store(), Leaving()
    replica = links(store, presence)
    stop = asyncio.Event()
    running = asyncio.create_task(replica.run(stop))
    channel = Channel()
    serving = await started(replica, held(store), channel)
    # The server cuts it short as it stops, then the replica's checks stop.
    serving.cancel()
    await presence.leaving.wait()
    stop.set()
    done, _ = await asyncio.wait({running}, timeout=SETTINGS.close_timeout / 4)
    assert not done
    presence.go.set()
    # Once they have, at once.
    async with asyncio.timeout(SETTINGS.close_timeout / 4):
        await running
    assert presence.newest == {}
    with pytest.raises(asyncio.CancelledError):
        await serving


async def test_a_replica_that_stops_waits_for_its_sessions_no_longer_than_close_timeout() -> None:
    store, presence = Store(), Leaving()
    replica = links(store, presence, close_timeout=0.2)
    stop = asyncio.Event()
    running = asyncio.create_task(replica.run(stop))
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.gone()
    await presence.leaving.wait()
    stop.set()
    async with asyncio.timeout(1):
        await running
    presence.go.set()
    await serving


# Resuming a session.


def resuming(session: str, received: int, **changes: Any) -> dict[str, Any]:
    """A hello that resumes ``session``, whose device received up to ``received``."""
    return hello(resume={"session": session, "received": received}, **changes)


async def opened(
    replica: Links, opening: Opening, channel: Channel, first: dict[str, Any] | None = None
) -> tuple[asyncio.Task[None], dict[str, Any]]:
    """Serve ``channel``, say ``first`` or a hello, and hear the cloud's."""
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(first or hello())
    answer = await channel.hear()
    assert answer["type"] == "hello", answer
    return serving, answer


@asynccontextmanager
async def running(*replicas: Links, heard: Bus) -> AsyncIterator[None]:
    """The replicas' hints, which ``heard`` carries, and their checks, while the block runs."""
    stop = asyncio.Event()
    tasks = [asyncio.create_task(replica.run(stop)) for replica in replicas]
    await until(lambda: len(heard.listening) == len(replicas))
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def session_of(replica: Links, channel: Channel) -> Any:
    """The session that ``replica`` holds on ``channel``."""
    [session] = [each for each in replica._held() if each._channel is channel]
    return session


# The cloud link's examples, and the test that replays each.
HERE = "devices/test_sessions.py::"
REPLAYED = {
    "errors.json": HERE + "test_the_errors_example_runs_as_it_says",
    "fallback.json": HERE + "test_the_fallback_example_runs_as_it_says",
    "first-message.json": HERE + "test_the_first_message_example_runs_as_it_says",
    "leave.json": HERE + "test_the_leave_example_runs_as_it_says",
    "lost-data.json": HERE + "test_the_lost_data_example_runs_as_it_says",
    "resume.json": HERE + "test_the_resume_example_runs_as_it_says",
    "conversation.json": HERE + "test_the_conversation_example_runs_as_it_says",
    "resume-after-idle.json": HERE + "test_the_resume_after_idle_example_runs_as_it_says",
    "resume-in-conversation.json": (
        HERE + "test_the_resume_in_conversation_example_runs_as_it_says"
    ),
    "resume-older-version.json": HERE + "test_the_resume_older_version_example_runs_as_it_says",
    "resume-older-drop-in.json": HERE + "test_the_resume_older_drop_in_example_runs_as_it_says",
    "room-closed.json": HERE + "test_the_examples_of_turns_run_as_they_say",
    "takeover.json": HERE + "test_the_takeover_example_runs_as_it_says",
    "turns.json": HERE + "test_the_examples_of_turns_run_as_they_say",
    "update.json": HERE + "test_the_update_example_runs_as_it_says",
    "update-hello.json": HERE + "test_the_update_hello_example_runs_as_it_says",
    "update-requests.json": HERE + "test_the_update_requests_example_runs_as_it_says",
    "update-required.json": (
        "devices/test_example.py::test_the_update_required_example_runs_as_it_says"
    ),
    "drop-in.json": "drop_ins/test_drop_ins.py::test_the_drop_in_examples_run_as_they_say",
    "setup-open.json": HERE + "test_the_setup_open_example_runs_as_it_says",
}
# The examples whose parts the cloud does not take, and why.
LEFT_OUT = {
    "reminder.json": (
        "The cloud opens no conversation of its own: that comes with the reminders "
        "(docs/decisions/0003-conversation-pipeline.md)."
    ),
    "session.json": (
        "The cloud reads its catalogue as the example does "
        "(test_the_session_example_s_catalogue_is_kept). It makes no MCP calls and takes no "
        "events: they come with the modules that make and take them "
        "(docs/decisions/0035-the-assistant-acts-on-its-device.md, links.py)."
    ),
}


def test_every_cloud_link_example_is_replayed() -> None:
    assert unaccounted("cloud", REPLAYED, LEFT_OUT) == []


class Example:
    """A cloud link example, run here: its sessions and its times are the cloud's own."""

    def __init__(self, name: str) -> None:
        path = platform_dir() / "cloud" / "examples" / name
        loaded = json.loads(path.read_text(encoding="utf-8"))
        self.steps = [step for step in loaded["messages"] if "from" in step]
        self.sessions: dict[str, str] = {}

    def device(self, index: int) -> dict[str, Any]:
        """The device's message ``index``, resuming the cloud's own session."""
        step = self.steps[index]
        assert step["from"] == "device"
        message = step["message"]
        if "resume" in message:
            resume = message["resume"]
            message = message | {"resume": resume | {"session": self.sessions[resume["session"]]}}
        return message

    def cloud(self, index: int) -> dict[str, Any]:
        """The cloud's message ``index``, as a session sends it, without its number."""
        step = self.steps[index]
        assert step["from"] == "cloud"
        return {name: value for name, value in step["message"].items() if name != "seq"}

    def check(self, said: dict[str, Any], index: int) -> None:
        """That the cloud said its message ``index``."""
        step = self.steps[index]
        assert step["from"] == "cloud"
        expected = step["message"]
        if said.get("type") == "hello":
            # One session of the example's is one of the cloud's.
            assert self.sessions.setdefault(expected["session"], said["session"]) == said["session"]
            said = said | {name: expected[name] for name in ("session", "time")}
        assert said == expected


async def test_the_takeover_example_runs_as_it_says() -> None:
    """The cloud link's example of a session that a newer connection resumes while the older
    holds it, which closes with 4000 and no bye; then of a new session, which ends the older's
    with bye replaced (Resuming a session, since 3.7)."""
    run = Example("takeover.json")
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    opening = held(store)
    first, second, third = Channel(), Channel(), Channel()
    async with running(replica, heard=bus):
        older = asyncio.create_task(replica.serve(first, opening))  # type: ignore[arg-type]
        first.say(run.device(0))
        run.check(await first.hear(), 1)
        # A call of the cloud's own, as its MCP client would send it.
        session_of(replica, first)._send(run.cloud(2))
        run.check(await first.hear(), 2)
        # The device's answer, 3, is lost on the way.
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(run.device(4))
        run.check(await second.hear(), 5)
        await older
        assert first.closed == 4000
        assert first.sent.empty()  # and no bye
        second.say(run.device(6))
        # Its pong counts what was handled, which the device's ping waits for here.
        resumed = session_of(replica, second)
        await until(lambda: resumed.received == 1)
        second.say(run.device(7))
        run.check(await second.hear(), 8)
        newest = asyncio.create_task(replica.serve(third, opening))  # type: ignore[arg-type]
        third.say(run.device(9))
        run.check(await second.hear(), 10)
        run.check(await third.hear(), 11)
        await newer
        assert second.closed == 1000
        third.gone()
        await newest


async def test_the_resume_example_runs_as_it_says() -> None:
    """The cloud link's example of a session resumed after a loss, then after the cloud asked
    its device to connect again, on another replica; then of a new session (Resuming a
    session)."""
    run = Example("resume.json")
    store, presence, bus, records = Store(), Presence(), Bus(), Records()
    here = links(store, presence, bus, records=records)
    there = links(store, presence, bus, records=records)
    opening = held(store)
    first, second, third, fourth = Channel(), Channel(), Channel(), Channel()
    async with running(here, there, heard=bus):
        serving = asyncio.create_task(here.serve(first, opening))  # type: ignore[arg-type]
        first.say(run.device(0))
        run.check(await first.hear(), 1)
        session = session_of(here, first)
        session._send(run.cloud(2))
        run.check(await first.hear(), 2)
        first.say(run.device(3))
        await until(lambda: session.received == 1)
        first.say(run.device(4))
        run.check(await first.hear(), 5)
        session._send(run.cloud(6))
        # Lost before the device receives it.
        first.gone()
        await serving
        serving = asyncio.create_task(here.serve(second, opening))  # type: ignore[arg-type]
        second.say(run.device(7))
        run.check(await second.hear(), 8)
        run.check(await second.hear(), 9)
        second.say(run.device(10))
        session = session_of(here, second)
        await until(lambda: session.received == 2)
        await here.going_away()
        run.check(await second.hear(), 11)
        await serving
        assert second.closed == 1012
        serving = asyncio.create_task(there.serve(third, opening))  # type: ignore[arg-type]
        third.say(run.device(12))
        run.check(await third.hear(), 13)
        third.say(run.device(14))
        await serving
        assert records.held == {}
        serving = asyncio.create_task(there.serve(fourth, opening))  # type: ignore[arg-type]
        fourth.say(run.device(15))
        run.check(await fourth.hear(), 16)
        fourth.gone()
        await serving


class HeldUp:
    """A session's handling, held up from ``handling`` until ``go``."""

    def __init__(self, session: Any) -> None:
        self.handling, self.go = asyncio.Event(), asyncio.Event()
        self._handle = session._handle
        session._handle = self.handle

    async def handle(self, seq: int, message: dict[str, Any]) -> None:
        self.handling.set()
        await self.go.wait()
        await self._handle(seq, message)


async def test_a_session_handed_over_handles_the_message_in_hand_and_nothing_more() -> None:
    store, records, bus = Store(), Records(), Bus()
    replica = links(store, hints=bus, records=records)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(replica, opening, first)
        session = session_of(replica, first)
        held_up = HeldUp(session)
        first.say({"type": "device.changed", "seq": 1})  # answered with an error
        first.say({"type": "device.changed", "seq": 2})
        await held_up.handling.wait()
        # Taken, and not handled: neither counts.
        first.say({"type": "ping", "received": 0})
        assert await first.hear() == {"type": "pong", "received": 0}
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(resuming(answer["session"], 0))
        await until(lambda: session.ending == TAKEN_OVER)
        # The older connection has not handed it over: nothing answers yet.
        await asyncio.sleep(0.05)
        assert second.sent.empty()
        held_up.go.set()
        # Once handed over, at once: the hint of the hand-over wakes the newer connection,
        # well within takeover_timeout.
        async with asyncio.timeout(SETTINGS.takeover_timeout / 2):
            resumed = await second.hear()
        assert (resumed["session"], resumed["resumed"], resumed["received"]) == (
            answer["session"],
            True,
            1,
        )
        # What the message in hand sent, the newer connection sends.
        error = await second.hear()
        assert (error["seq"], error["reply_to"]) == (1, 1)
        await older
        assert first.closed == 4000
        # The device sends 2 again, which the newer one handles.
        second.say({"type": "device.changed", "seq": 2})
        assert (await second.hear())["reply_to"] == 2
        second.gone()
        await newer


class Gated(Channel):
    """A connection whose device reads what the cloud sends only while ``reading`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()
        self.reading.set()

    async def send(self, text: str) -> None:
        await self.reading.wait()
        await super().send(text)


async def test_a_session_taken_over_drops_what_waits_to_be_sent() -> None:
    """The newer connection sends it again (Resuming a session): the older one closes with
    4000 without it."""
    store, records, bus = Store(), Records(), Bus()
    replica = links(store, hints=bus, records=records)
    opening = held(store)
    first, second = Gated(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(replica, opening, first)
        session = session_of(replica, first)
        first.reading.clear()
        for seq in (1, 2, 3):
            first.say({"type": "device.changed", "seq": seq})  # each answered with an error
        # The first error leaves once the device reads, and the others wait behind it.
        await until(lambda: session._outbox.qsize() == 2)
        newer, resumed = await opened(replica, opening, second, resuming(answer["session"], 0))
        assert resumed["resumed"] is True
        # Only the close waits now.
        await until(lambda: session._outbox.qsize() == 1)
        first.reading.set()
        await older
        assert first.closed == 4000
        assert [first.sent.get_nowait()["reply_to"] for _ in range(first.sent.qsize())] == [1]
        assert [(await second.hear())["reply_to"] for _ in range(3)] == [1, 2, 3]
        second.gone()
        await newer


async def test_a_session_whose_message_in_hand_must_be_stopped_is_not_resumed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, records, bus = Store(), Records(), Bus()
    replica = links(store, hints=bus, records=records, close_timeout=0.2, takeover_timeout=0.4)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(replica, opening, first)
        held_up = HeldUp(session_of(replica, first))
        first.say({"type": "device.changed", "seq": 1})
        await held_up.handling.wait()
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(resuming(answer["session"], 0))
        # Not handed over: the older connection's session ends, and the newer gets a new one.
        assert await first.hear() == {"type": "bye", "reason": "replaced"}
        await older
        assert first.closed == 1000
        resumed = await second.hear()
        assert resumed["resumed"] is False
        assert resumed["session"] != answer["session"]
        assert records.held[opening.device_id].record.session == UUID(resumed["session"])
        second.gone()
        await newer
    assert why_new(caplog) == ["gone"]


def why_new(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Why each resume that failed got a new session."""
    return [
        each.why  # type: ignore[attr-defined]
        for each in caplog.records
        if each.getMessage() == "a device's session could not be resumed: it gets a new one"
    ]


async def test_a_session_not_handed_over_in_time_is_not_resumed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, presence, records, bus = Store(), Presence(), Records(), Bus()
    # One replica hears no hints, as one cut off from Redis.
    deaf = links(store, presence, Hints(), records=records)
    replica = links(store, presence, bus, records=records, takeover_timeout=0.2)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(deaf, opening, first)
        newer, resumed = await opened(replica, opening, second, resuming(answer["session"], 0))
        assert resumed["resumed"] is False
        assert why_new(caplog) == ["not_handed"]
        # The new session replaced the older, which its connection no longer writes.
        first.gone()
        await older
        assert records.held[opening.device_id].record.session == UUID(resumed["session"])
        assert records.held[opening.device_id].owner == session_of(replica, second).connection
        second.gone()
        await newer


class Arriving(Presence):
    """The presence, which runs ``arriving`` as a connection becomes its device's newest."""

    def __init__(self) -> None:
        super().__init__()
        self.arriving: Callable[[], None] = lambda: None

    async def arrive(self, device_id: UUID, connection: UUID) -> UUID | None:
        self.arriving()
        return await super().arrive(device_id, connection)


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_session_taken_over_as_it_starts_hands_it_over(claimed: bool) -> None:
    """A newer connection that resumes the session as the older starts it: the older closes
    with 4000 once it handed the session over, and ends it with bye replaced otherwise."""
    store, presence, records = Store(), Arriving(), Records()
    replica = links(store, presence, records=records)
    opening = held(store)
    newer = uuid.uuid7()

    def arriving() -> None:
        if claimed:
            records.held[opening.device_id].taker = newer
        for session in replica._held():
            session.end(TAKEN_OVER)

    presence.arriving = arriving
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(hello())
    if claimed:
        await serving
        assert channel.sent.empty()
        assert channel.closed == 4000
        assert records.held[opening.device_id].owner == newer
    else:
        assert await channel.hear() == {"type": "bye", "reason": "replaced"}
        await serving
        assert channel.closed == 1000


class Starting(Records):
    """The sessions' records, in which ``meanwhile`` runs as a session starts, before its
    connection holds it."""

    def __init__(self) -> None:
        super().__init__()
        self.meanwhile: Callable[[UUID], None] = lambda _: None

    async def start(self, record: Record, connection: UUID) -> None:
        await super().start(record, connection)
        self.meanwhile(record.device_id)


@pytest.mark.parametrize("meanwhile", ["claimed", "replaced"])
async def test_a_session_claimed_before_its_connection_holds_it_is_found_so(
    meanwhile: str,
) -> None:
    """A newer connection's claim, or its new session, that comes as the session starts finds
    no session held to hint: the connection finds it once it holds the session."""
    store, records = Store(), Starting()
    replica = links(store, records=records)
    opening = held(store)
    newer = uuid.uuid7()

    def starting(device_id: UUID) -> None:
        if meanwhile == "claimed":
            records.held[device_id].taker = newer
        else:
            replacing = Record(uuid.uuid7(), device_id, REGISTERED, "{}", MINOR)
            records.held[device_id] = Held(replacing, newer)

    records.meanwhile = starting
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(hello())
    if meanwhile == "claimed":
        await serving
        assert channel.sent.empty()
        assert channel.closed == 4000
    else:
        assert await channel.hear() == {"type": "bye", "reason": "replaced"}
        await serving
        assert channel.closed == 1000
    assert records.held[opening.device_id].owner == newer


async def test_a_resume_that_a_newer_one_supersedes_takes_nothing_and_closes_with_4000(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The session goes on on the newer connection, which claimed it while this one waited:
    this one starts no new session in its place."""
    store, presence, records, bus = Store(), Presence(), Records(), Bus()
    deaf = links(store, presence, Hints(), records=records)
    replica = links(store, presence, bus, records=records, takeover_timeout=0.2)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(deaf, opening, first)
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(resuming(answer["session"], 0))
        kept = records.held[opening.device_id]
        await until(lambda: kept.taker is not None)
        newest = uuid.uuid7()
        claimed = await records.claim(
            opening.device_id, newest, kept.record.session, REGISTERED, kept.record.terms, MINOR
        )
        assert claimed is Claim.WAITING
        await newer
        assert second.sent.empty()
        assert second.closed == 4000
        assert records.held[opening.device_id] is kept
        assert (kept.record.session, kept.taker) == (UUID(answer["session"]), newest)
        first.gone()
        await older
    assert why_new(caplog) == []


ENDS = [
    pytest.param(lambda channel, _: channel.gone(), True, id="lost"),
    pytest.param(lambda channel, _: channel.gone(1000), True, id="closed"),
    pytest.param(lambda channel, _: channel.gone(1001), True, id="going away"),
    pytest.param(lambda _, session: session.end(RECONNECT), True, id="reconnect"),
    pytest.param(lambda channel, _: channel.gone(1002), False, id="protocol error"),
    pytest.param(lambda channel, _: channel.gone(1007), False, id="invalid text"),
    pytest.param(lambda channel, _: channel.gone(1008), False, id="policy"),
    pytest.param(lambda channel, _: channel.gone(1009), False, id="too big"),
    pytest.param(
        lambda channel, _: channel.say({"type": "bye", "reason": "stopping"}),
        False,
        id="the device's bye",
    ),
    pytest.param(lambda _, session: session.end("revoked"), False, id="the cloud's bye"),
    pytest.param(lambda channel, _: channel.say("not JSON"), False, id="invalid message"),
]


@pytest.mark.parametrize(("ending", "kept"), ENDS)
async def test_a_session_is_kept_after_a_pause_and_forgotten_once_it_ends(
    ending: Callable[[Channel, Any], None], kept: bool
) -> None:
    """A loss, a close but for 1002, 1007, 1008 and 1009, and a reconnect leave the session to
    resume; any bye ends it for good (Resuming a session)."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    ending(channel, session_of(replica, channel))
    await serving
    assert (opening.device_id in records.held) is kept
    if kept:
        assert records.held[opening.device_id].owner is None


async def test_a_session_whose_record_a_newer_one_replaced_ends_at_the_next_check() -> None:
    """A newer session that started but has not arrived yet replaces the record before the
    presence: the older ends as replaced, and leaves the newer's record as it is."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    newer = Held(Record(uuid.uuid7(), opening.device_id, REGISTERED, "{}", MINOR), uuid.uuid7())
    records.held[opening.device_id] = newer
    await replica._check(replica._held())
    assert await channel.hear() == {"type": "bye", "reason": "replaced"}
    await serving
    assert records.held[opening.device_id] is newer


class Unclosed(Channel):
    """A connection whose close waits for ever, as uvicorn's for a Close from a device that is
    gone."""

    async def close(self, code: int) -> None:
        self.closed = code
        await asyncio.Event().wait()


async def test_a_silent_session_is_given_up_at_once_and_kept_to_resume() -> None:
    """Its connection is closed without a close, and without waiting (Staying connected)."""
    store, records = Store(), Records()
    replica = links(
        store, records=records, ping_interval=0.05, hello_timeout=0.05, close_timeout=30
    )
    opening = held(store)
    channel = Unclosed()
    serving = await started(replica, opening, channel)
    async with asyncio.timeout(5):
        await serving
    assert channel.closed is None
    assert replica._held() == []
    assert records.held[opening.device_id].owner is None


class Slow(Store):
    """A registry that takes ``delay`` to keep a hello, as a slow one would, or as a takeover
    waits for a hand-over."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    async def describe(self, *args: Any) -> Kept | None:
        await asyncio.sleep(self.delay)
        return await super().describe(*args)


# Established at once, later than hello_timeout, and later than the whole window.
@pytest.mark.parametrize("establishing", [0, 0.3, 0.6, 1])
async def test_the_first_message_after_the_hellos_may_come_hello_timeout_later(
    establishing: float,
) -> None:
    """The device pings once it reads the cloud's hello, which may take hello_timeout to
    reach it: the cloud waits that much longer for its first message. The silence is timed
    from when the cloud reads the device's hello, since that hello_timeout holds whatever the
    cloud does before its own (Staying connected, since 3.11)."""
    store = Slow(establishing)
    replica = links(store, ping_interval=0.2, hello_timeout=0.2)
    loop = asyncio.get_running_loop()
    said = loop.time()
    serving = await started(replica, held(store), Channel())
    async with asyncio.timeout(5):
        await serving
    # hello_timeout and three intervals from the device's hello, neither three intervals
    # alone nor four, and once the session is established, if that took longer.
    given_up = max(0.2 + 3 * 0.2, establishing)
    assert given_up - 0.05 <= loop.time() - said < given_up + 0.2


async def test_the_silence_is_timed_from_the_device_s_hello_however_late_it_comes() -> None:
    """Within hello_timeout, its own wait (Staying connected)."""
    store = Store()
    replica = links(store, ping_interval=0.2, hello_timeout=0.4)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    # Late, with 0.2 s of hello_timeout to spare, as the other tests leave: a clock started at
    # the connection would end 0.8 s after the hello.
    await asyncio.sleep(0.2)
    loop = asyncio.get_running_loop()
    said = loop.time()
    channel.say(hello())
    assert (await channel.hear())["type"] == "hello"
    async with asyncio.timeout(5):
        await serving
    # hello_timeout and three intervals from the hello, not from the connection.
    assert 1 - 0.05 <= loop.time() - said < 1 + 0.2


async def test_after_its_first_message_three_intervals_of_silence_give_a_session_up() -> None:
    """Without the first message's hello_timeout (Staying connected, since 3.11)."""
    store = Store()
    replica = links(store, ping_interval=0.2, hello_timeout=0.4)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say({"type": "ping", "received": 0})
    assert (await channel.hear())["type"] == "pong"
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    async with asyncio.timeout(5):
        await serving
    # Three intervals, from about when the ping was read: not four.
    assert 0.6 - 0.05 <= loop.time() - started_at < 0.8


async def test_a_dropped_message_counts_as_handled() -> None:
    store = Store()
    replica = links(store, backlog=1)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    # The first waits its turn, and the others are dropped.
    for seq in range(1, 6):
        channel.say({"type": "device.changed", "seq": seq})
    told = [await channel.hear() for _ in range(2)]
    assert [each["reply_to"] for each in told] == [2, 1]
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 5}
    channel.gone()
    await serving


@pytest.mark.parametrize(
    ("replay", "ping", "received", "again"),
    [
        # What the device said it received, the cloud keeps no more.
        (1000, 2, 1, None),
        (1000, 2, 2, [3]),
        (1000, 2, 3, []),
        (1000, None, 0, [1, 2, 3]),
        # And it keeps no more than replay.
        (2, None, 0, None),
        (2, None, 1, [2, 3]),
        # What it did not send, the device cannot have received.
        (1000, None, 4, None),
    ],
)
async def test_a_resumed_session_sends_again_what_its_device_did_not_receive(
    caplog: pytest.LogCaptureFixture,
    replay: int,
    ping: int | None,
    received: int,
    again: list[int] | None,
) -> None:
    store, records = Store(), Records()
    replica = links(store, records=records, replay=replay)
    opening = held(store)
    first, second = Channel(), Channel()
    older, answer = await opened(replica, opening, first)
    for seq in (1, 2, 3):
        first.say({"type": "device.changed", "seq": seq})
    assert [(await first.hear())["seq"] for _ in range(3)] == [1, 2, 3]
    if ping is not None:
        first.say({"type": "ping", "received": ping})
        assert await first.hear() == {"type": "pong", "received": 3}
    first.gone()
    await older
    newer, resumed = await opened(replica, opening, second, resuming(answer["session"], received))
    if again is None:
        assert resumed["resumed"] is False
        assert why_new(caplog) == ["received"]
    else:
        assert (resumed["session"], resumed["resumed"], resumed["received"]) == (
            answer["session"],
            True,
            3,
        )
        sent = [await second.hear() for _ in again]
        assert [(each["seq"], each["reply_to"]) for each in sent] == [(n, n) for n in again]
    second.say({"type": "ping", "received": 0})
    assert (await second.hear())["type"] == "pong"
    second.gone()
    await newer


async def test_a_resumed_session_takes_what_its_hello_says_now() -> None:
    """The device's time zone, languages and allowed classes, and the conversation it names,
    which the cloud ends after what it sends again (The session, hello: A resuming hello)."""
    store = Store()
    replica = links(store)
    opening = held(store)
    first, second = Channel(), Channel()
    older, answer = await opened(replica, opening, first)
    first.say({"type": "device.changed", "seq": 1})
    assert (await first.hear())["seq"] == 1
    first.gone()
    await older
    conversation = str(uuid.uuid7())
    newer, resumed = await opened(
        replica,
        opening,
        second,
        resuming(
            answer["session"],
            0,
            time_zone="Europe/Paris",
            languages=["en"],
            allowed_classes=["informational"],
            conversation=conversation,
        ),
    )
    assert resumed["resumed"] is True
    assert (await second.hear())["seq"] == 1
    assert await second.hear() == {
        "type": "conversation.end",
        "seq": 2,
        "conversation": conversation,
        "reason": "lost",
    }
    session = session_of(replica, second)
    assert (session.hello.time_zone, session.hello.languages) == ("Europe/Paris", ("en",))
    assert session.hello.allowed_classes == ("informational",)
    second.gone()
    await newer


@pytest.mark.parametrize(
    ("received", "again", "lost"),
    [
        pytest.param(0, True, False, id="its end sent again"),
        pytest.param(0, False, True, id="another named"),
        pytest.param(1, True, True, id="its end received"),
    ],
)
async def test_a_resume_sends_no_lost_after_the_clouds_own_end(
    received: int, again: bool, lost: bool
) -> None:
    """The cloud's conversation.end of the conversation that the hello names, among what it
    sends again, is the only one it sends (Resuming a session, since 3.10)."""
    store = Store()
    replica = links(store)
    opening = held(store)
    first, second = Channel(), Channel()
    conversation = str(uuid.uuid7())
    older, answer = await opened(replica, opening, first, hello(conversation=conversation))
    end = {"type": "conversation.end", "seq": 1, "conversation": conversation, "reason": "lost"}
    assert await first.hear() == end
    first.gone()
    await older
    named = conversation if again else str(uuid.uuid7())
    newer, _ = await opened(
        replica, opening, second, resuming(answer["session"], received, conversation=named)
    )
    if received == 0:
        assert await second.hear() == end
    if lost:
        assert await second.hear() == {**end, "seq": 2, "conversation": named}
    # Nothing more before the answer to what the device sends next.
    second.say({"type": "ping", "received": 1})
    assert (await second.hear())["type"] == "pong"
    second.gone()
    await newer


def unregistered(records: Records, opening: Opening) -> None:
    held = records.held[opening.device_id]
    held.record = dataclasses.replace(held.record, registered=REGISTERED + timedelta(seconds=1))


def newer_version(records: Records, opening: Opening) -> None:
    held = records.held[opening.device_id]
    held.record = dataclasses.replace(held.record, minor=MINOR + 1)


@pytest.mark.parametrize(
    ("changes", "meanwhile", "why"),
    [
        ({"session": str(uuid.uuid7())}, None, "gone"),
        ({}, unregistered, "registration"),
        ({}, newer_version, "version"),
        ({"protocol": "3.7"}, None, "terms"),
        ({"device": {"kind": "robot", "model": "concept-v0", "software": "0.5.0"}}, None, "terms"),
        ({"conversations": False}, None, "terms"),
        ({"media": []}, None, "terms"),
    ],
)
async def test_a_resume_the_cloud_cannot_take_gets_a_new_session(
    caplog: pytest.LogCaptureFixture,
    changes: dict[str, Any],
    meanwhile: Callable[[Records, Opening], None] | None,
    why: str,
) -> None:
    """Only the device's session, under the registration of its connection (SEC-6), on the
    terms of its first hello, of a version the cloud speaks (Resuming a session)."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    first, second = Channel(), Channel()
    older, answer = await opened(replica, opening, first)
    first.gone()
    await older
    if meanwhile is not None:
        meanwhile(records, opening)
    asked = {"session": answer["session"]} | changes
    resume = hello(**{name: value for name, value in asked.items() if name != "session"})
    resume["resume"] = {"session": asked["session"], "received": 0}
    newer, resumed = await opened(replica, opening, second, resume)
    assert resumed["resumed"] is False
    assert resumed["session"] != answer["session"]
    assert why_new(caplog) == [why]
    second.gone()
    await newer


async def test_a_resume_after_a_new_session_takes_the_new_one_only() -> None:
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    first, second, third = Channel(), Channel(), Channel()
    older, answer = await opened(replica, opening, first)
    first.gone()
    await older
    newer, _ = await opened(replica, opening, second)
    second.gone()
    await newer
    newest, resumed = await opened(replica, opening, third, resuming(answer["session"], 0))
    assert resumed["resumed"] is False
    third.gone()
    await newest


@pytest.mark.parametrize(("last", "resumed"), [("x", True), ("y", False)])
async def test_a_session_s_record_keeps_a_digest_of_its_terms(last: str, resumed: bool) -> None:
    """What a device adds to its terms costs the record 64 characters, whatever its size, and a
    resume still compares all of them (ADR-0013, decision 1)."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    first, second = Channel(), Channel()
    device = hello()["device"]
    big = hello(device=device | {"notes": "x" * 1_000_000})
    older, answer = await opened(replica, opening, first, big)
    assert len(records.held[opening.device_id].record.terms) == 64
    first.gone()
    await older
    again = resuming(answer["session"], 0, device=device | {"notes": "x" * 999_999 + last})
    newer, resume = await opened(replica, opening, second, again)
    assert resume["resumed"] is resumed
    second.gone()
    await newer


async def test_a_resume_keeps_the_events_its_session_began_with() -> None:
    """A resuming hello's events are not read: those declared since wait for a new session
    (hello: A resuming hello)."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    first, second = Channel(), Channel()
    older, answer = await opened(replica, opening, first)
    first.gone()
    await older
    event = {"name": "button.pressed", "description": "A button.", "schema": {"type": "object"}}
    resume = resuming(answer["session"], 0, events=[event])
    newer, resumed = await opened(replica, opening, second, resume)
    assert (resumed["session"], resumed["resumed"]) == (answer["session"], True)
    assert resumed["events"] == answer["events"]
    second.gone()
    await newer


class Unreliable(Records):
    """Records whose call ``failing`` fails, as when Redis is unavailable."""

    def __init__(self, failing: str) -> None:
        super().__init__()
        self.failing = failing

    async def forget(self, device_ids: Collection[UUID]) -> None:
        if self.failing == "forget":
            raise ConnectionError("Redis is unavailable")
        await super().forget(device_ids)

    async def end(self, device_id: UUID, connection: UUID, session: UUID) -> None:
        if self.failing == "end":
            raise ConnectionError("Redis is unavailable")
        await super().end(device_id, connection, session)


@pytest.mark.parametrize("failing", ["forget", "end"])
@pytest.mark.parametrize(
    "pausing",
    [
        pytest.param(lambda channel, _: channel.gone(), id="lost"),
        pytest.param(lambda _, session: session.end(RECONNECT), id="reconnect"),
    ],
)
async def test_a_leave_that_completes_as_its_session_pauses_ends_it_for_good(
    failing: str, pausing: Callable[[Channel, Any], None]
) -> None:
    """Its device left, so nothing resumes the session, whether its connection was lost or
    the cloud paused it: both its removal and its end forget it, so that either does should
    the other fail."""
    store, records = Store(), Unreliable(failing)
    removing, removed = asyncio.Event(), asyncio.Event()

    async def held_up() -> None:
        removing.set()
        await removed.wait()

    store.removing = held_up
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    [session] = replica._held()
    channel.say({"type": "leave", "seq": 1})
    async with asyncio.timeout(5):
        await removing.wait()
    # The session pauses while the leave is in hand, waiting for it.
    pausing(channel, session)
    await until(lambda: session._halted)
    removed.set()
    async with asyncio.timeout(5):
        await serving
    assert session.ending == "left"
    assert opening.device_id not in records.held


class HeldBack:
    """The replicas' records, but for one replica's first keep, which waits for ``go``, as
    the next step of a busy replica, or a slow round trip to Redis, would."""

    def __init__(self, records: Records) -> None:
        self._records = records
        self.go, self.waiting = asyncio.Event(), asyncio.Event()
        self._first = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._records, name)

    async def keep(self, held: Sequence[tuple[UUID, UUID, UUID]]) -> Any:
        if self._first:
            self._first = False
            self.waiting.set()
            await self.go.wait()
        return await self._records.keep(held)


class Dropped(Channel):
    """A connection that the device dropped: its close is never answered, as on a TCP
    connection that is gone."""

    async def close(self, code: int) -> None:
        self.closed = code
        await asyncio.Event().wait()


async def test_a_new_session_replaced_as_it_begins_leaves_the_device_to_the_newer() -> None:
    """Two new sessions of one device begin at once, on two replicas: the one that the record
    no longer names ends with bye replaced, and takes nothing from the newer one."""
    store, presence, records, bus = Store(), Presence(), Records(), Bus()
    slow = HeldBack(records)
    busy = links(store, presence, bus, records=slow, close_timeout=0.2)  # type: ignore[arg-type]
    other = links(store, presence, bus, records=records)
    opening = held(store)
    older, newer = Dropped(), Channel()
    async with running(busy, other, heard=bus):
        serving_older = asyncio.create_task(busy.serve(older, opening))  # type: ignore[arg-type]
        older.say(hello())
        # The older connection's new session is in the record, and its keep waits.
        async with asyncio.timeout(5):
            await slow.waiting.wait()
        serving_newer, _ = await opened(other, opening, newer)
        slow.go.set()
        assert await older.hear() == {"type": "bye", "reason": "replaced"}
        await serving_older
        session = session_of(other, newer)
        assert session.ending is None
        assert presence.newest[opening.device_id] == session.connection
        newer.gone()
        await serving_newer


class Muted(Bus):
    """Hints that, once ``left`` more were published, wait for ever, as Redis that no longer
    answers would."""

    def __init__(self) -> None:
        super().__init__()
        self.left: int | None = None

    async def publish(self, device_ids: Collection[UUID]) -> None:
        if self.left is not None:
            if self.left == 0:
                await asyncio.Event().wait()
            self.left -= 1
        await super().publish(device_ids)


async def test_a_hand_over_whose_hint_does_not_leave_ends_within_one_close_timeout() -> None:
    """Handed over all the same: the older connection closes with 4000 within close_timeout,
    and the newer one finds the session at its last try."""
    store, records, bus = Store(), Records(), Muted()
    replica = links(store, hints=bus, records=records, close_timeout=0.2, takeover_timeout=0.4)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older, answer = await opened(replica, opening, first)
        # The claim's hint leaves, the hand-over's does not.
        bus.left = 1
        started_at = asyncio.get_running_loop().time()
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(resuming(answer["session"], 0))
        async with asyncio.timeout(2):
            await older
        assert asyncio.get_running_loop().time() - started_at < 0.3
        assert first.closed == 4000
        resumed = await second.hear()
        assert (resumed["session"], resumed["resumed"]) == (answer["session"], True)
        second.gone()
        await newer


class TakenAtOnce(Unanswered):
    """Records whose session a newer connection claims as soon as it starts, and that Redis
    no longer answers then."""

    async def keep(self, held: Sequence[tuple[UUID, UUID, UUID]]) -> Any:
        for device_id, _, _ in held:
            self.held[device_id].taker = uuid.uuid7()
        return await super().keep(held)


async def test_a_session_taken_over_as_it_begins_ends_within_one_close_timeout() -> None:
    """Giving it up, its bye and its close together (ADR-0012, decision 2)."""
    store = Store()
    replica = links(store, records=TakenAtOnce(), close_timeout=0.2)
    channel = Deaf()
    started_at = asyncio.get_running_loop().time()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello())
    async with asyncio.timeout(2):
        await serving
    assert channel.closed is not None
    assert asyncio.get_running_loop().time() - started_at < 0.3


# Updates (the cloud link 3.8: Updates, Update required).


async def test_a_hello_below_the_lowest_is_kept_then_told_to_update() -> None:
    store, lowests = Store(), Lowests()
    lowests.software[("robot", "concept-v0")] = "0.5.0"
    described: list[int] = []
    store.describing = lambda: described.append(1)
    replica = links(store, lowests=lowests)
    channel = Channel()
    opening = held(store)
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(hello())
    assert await channel.hear() == {"type": "bye", "reason": "update_required"}
    async with asyncio.timeout(2):
        await serving
    assert channel.closed == 1000
    # Kept first, so that the app sees what it runs; and only its own model was asked.
    assert described == [1]
    assert lowests.asked == [{("robot", "concept-v0")}]
    assert replica._held() == []


@pytest.mark.parametrize(
    "said",
    [
        pytest.param({"protocol": "3.7"}, id="a minor below the lowest"),
        pytest.param(
            {"device": {"kind": "robot", "model": "concept-v0", "software": "v0.6.0"}},
            id="software that SemVer cannot read",
        ),
    ],
)
async def test_a_hello_that_the_lowests_refuse_is_told_to_update(said: dict[str, Any]) -> None:
    store, lowests = Store(), Lowests()
    lowests.link[3] = 8
    lowests.software[("robot", "concept-v0")] = "0.1.0"
    replica = links(store, lowests=lowests)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello(**said))
    assert await channel.hear() == {"type": "bye", "reason": "update_required"}
    await serving


async def test_a_hello_at_the_lowest_opens_a_session() -> None:
    store, lowests = Store(), Lowests()
    lowests.link[3] = 8
    lowests.software[("robot", "concept-v0")] = "0.4.0"
    # Another model's lowest holds this one to nothing.
    lowests.software[("robot", "concept-v1")] = "9.0.0"
    replica = links(store, lowests=lowests)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.gone()
    await serving


async def test_a_check_ends_the_sessions_that_a_raised_lowest_refuses() -> None:
    store, lowests = Store(), Lowests()
    replica = links(store, lowests=lowests)
    older, newer = Channel(), Channel()
    first = await started(replica, held(store), older)
    second = asyncio.create_task(replica.serve(newer, held(store)))  # type: ignore[arg-type]
    newer.say(hello(device={"kind": "robot", "model": "concept-v1", "software": "0.4.0"}))
    assert (await newer.hear())["type"] == "hello"
    lowests.asked.clear()
    await replica._check(replica._held())
    # Nothing raised yet: both go on.
    assert older.sent.empty() and newer.sent.empty()
    lowests.software[("robot", "concept-v0")] = "0.4.1"
    await replica._check(replica._held())
    assert await older.hear() == {"type": "bye", "reason": "update_required"}
    await first
    assert older.closed == 1000
    # One ask for every model that the replica's sessions have.
    assert lowests.asked == [{("robot", "concept-v0"), ("robot", "concept-v1")}] * 2
    newer.say({"type": "ping", "received": 0})
    assert await newer.hear() == {"type": "pong", "received": 0}
    newer.gone()
    await second


async def test_a_check_asks_no_lowests_for_sessions_without_a_hello() -> None:
    store, lowests = Store(), Lowests()
    replica = links(store, lowests=lowests)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert len(replica._held()) == 1
    await replica._check(replica._held())
    assert lowests.asked == []
    channel.gone()
    await serving


async def test_a_check_ends_the_sessions_that_a_raised_lowest_of_the_link_refuses() -> None:
    store, lowests = Store(), Lowests()
    replica = links(store, lowests=lowests)
    older, newer = Channel(), Channel()
    first = asyncio.create_task(replica.serve(older, held(store)))  # type: ignore[arg-type]
    older.say(hello(protocol="3.7"))
    assert (await older.hear())["protocol"] == "3.7"
    second = await started(replica, held(store), newer)
    lowests.link[3] = 8
    await replica._check(replica._held())
    assert await older.hear() == {"type": "bye", "reason": "update_required"}
    await first
    newer.say({"type": "ping", "received": 0})
    assert await newer.hear() == {"type": "pong", "received": 0}
    newer.gone()
    await second


async def test_a_check_leaves_a_session_whose_leave_is_in_hand_to_its_leave() -> None:
    """A device below a lowest raised as it leaves is still removed, and told so."""
    store, lowests = Store(), Lowests()
    removing, removed = asyncio.Event(), asyncio.Event()

    async def held_up() -> None:
        removing.set()
        await removed.wait()

    store.removing = held_up
    replica = links(store, lowests=lowests)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    channel.say({"type": "leave", "seq": 1})
    async with asyncio.timeout(5):
        await removing.wait()
    lowests.software[("robot", "concept-v0")] = "0.4.1"
    await replica._check(replica._held())
    # As a database's round trip outlasts the check.
    await asyncio.sleep(0.05)
    removed.set()
    assert await channel.hear() == {"type": "bye", "reason": "left"}
    async with asyncio.timeout(5):
        await serving
    assert opening.device_id not in store.held


class Arrival(Presence):
    """The presence, which holds a connection that becomes its device's newest until ``go``
    is set."""

    def __init__(self) -> None:
        super().__init__()
        self.arriving, self.go = asyncio.Event(), asyncio.Event()

    async def arrive(self, device_id: UUID, connection: UUID) -> UUID | None:
        self.arriving.set()
        await self.go.wait()
        return await super().arrive(device_id, connection)


async def test_a_lowest_raised_as_a_hello_is_taken_ends_its_session_at_once() -> None:
    """A check that runs before the session is held does not see it: the hello reads the
    lowests again once it is, so that a raised lowest applies within one check."""
    store, lowests, presence = Store(), Lowests(), Arrival()
    replica = links(store, presence, lowests=lowests)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello())
    async with asyncio.timeout(5):
        await presence.arriving.wait()
    lowests.software[("robot", "concept-v0")] = "0.4.1"
    await replica._check(replica._held())
    presence.go.set()
    assert await channel.hear() == {"type": "bye", "reason": "update_required"}
    async with asyncio.timeout(5):
        await serving
    assert channel.closed == 1000


async def handled(channel: Channel, seq: int) -> None:
    """Wait for the cloud to have handled the device's messages up to ``seq``: a ping is
    answered as it comes, with the last number handled."""
    async with asyncio.timeout(5):
        while True:
            channel.say({"type": "ping", "received": 0})
            if (await channel.hear())["received"] >= seq:
                return
            await asyncio.sleep(0.01)


PING = {"type": "ping", "received": 0}
NEWER_VERSION = {"type": "bye", "reason": "newer_version"}


async def quieted(channel: Channel) -> None:
    """The device's first ping on ``channel``, which resumed a session older than both sides,
    its pong, and the bye that ends the session once quiet (the cloud link 3.18, The session,
    hello: A session older than both sides)."""
    channel.say(PING)
    assert (await channel.hear())["type"] == "pong"
    assert await channel.hear() == NEWER_VERSION


UPDATE = {
    "channel": "beta",
    "automatic": False,
    "available": "0.5.0",
    "install": {"version": "0.5.0", "state": "downloading", "progress": 5},
}


async def test_device_changed_s_updates_are_kept_in_a_session_of_3_8() -> None:
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say({"type": "device.changed", "seq": 1, "update": UPDATE})
    channel.say({"type": "device.changed", "seq": 2, "languages": ["en"]})
    await handled(channel, 2)
    # Whole, and only when it comes.
    assert store.reports == [UpdateReport.read(UPDATE)]
    channel.gone()
    await serving


async def test_a_session_before_3_8_keeps_no_updates_from_device_changed() -> None:
    store = Store()
    replica = links(store)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello(protocol="3.7"))
    assert (await channel.hear())["protocol"] == "3.7"
    channel.say({"type": "device.changed", "seq": 1, "update": UPDATE})
    await handled(channel, 1)
    assert store.reports == []
    channel.gone()
    await serving


async def test_updates_that_cannot_be_kept_are_answered_and_the_session_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store()

    async def failing() -> None:
        raise RuntimeError("the database is gone")

    store.reporting = failing
    replica = links(store)
    channel = Channel()
    serving = await started(replica, held(store), channel)
    channel.say({"type": "device.changed", "seq": 1, "update": UPDATE})
    answer = await channel.hear()
    assert (answer["type"], answer["reply_to"], answer["code"]) == ("error", 1, "internal")
    [record] = [
        each for each in caplog.records if each.msg == "a device's report could not be kept"
    ]
    assert record.exc_info is not None
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 1}
    channel.gone()
    await serving


class Snapshot(Lowests):
    """The lowests, whose second read, a hello's once its session is held, takes them as
    they are, then waits for ``go``: a lowest raised meanwhile is not in it."""

    def __init__(self) -> None:
        super().__init__()
        self.reading, self.go = asyncio.Event(), asyncio.Event()

    async def allowed(self, models: Collection[tuple[str, str]]) -> Any:
        kept = await super().allowed(models)
        if len(self.asked) == 2:
            self.reading.set()
            await self.go.wait()
        return kept


async def test_a_lowest_raised_during_the_second_read_ends_its_session_at_the_check() -> None:
    """The second read may miss a lowest raised as it reads: the session is held by then, so
    a check that runs meanwhile ends it."""
    store, lowests = Store(), Snapshot()
    replica = links(store, lowests=lowests)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello())
    async with asyncio.timeout(5):
        await lowests.reading.wait()
    lowests.software[("robot", "concept-v0")] = "0.4.1"
    await replica._check(replica._held())
    lowests.go.set()
    assert await channel.hear() == {"type": "bye", "reason": "update_required"}
    async with asyncio.timeout(5):
        await serving
    assert channel.closed == 1000


# Update notices and requests (since 3.9).

ROBOT = {"kind": "robot", "model": "concept-v0", "software": "0.6.3"}
STABLE = {"channel": "stable", "channels": ["stable", "beta"], "automatic": False}


def hello_3_9(**changes: Any) -> dict[str, Any]:
    """A robot's hello of 3.9, on 0.6.3, that follows stable, whose example file offers it
    0.8.0 (the update channels' examples/stable.json)."""
    return hello(**({"protocol": "3.9", "device": ROBOT, "update": STABLE} | changes))


NOTICE = {"type": "update.notice", "seq": 1, "channel": "stable", "version": "0.8.0"}


async def test_a_session_of_3_9_is_told_once_of_the_release_that_its_channel_offers() -> None:
    store = Store()
    replica = links(store, releases=Releases(example("stable")))
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel, hello_3_9())
    assert await channel.hear() == NOTICE
    # As a check would, once a session.
    session_of(replica, channel).notice()
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 0}
    channel.gone()
    await serving


@pytest.mark.parametrize(
    "first",
    [
        hello_3_9(protocol="3.8"),
        hello(protocol="3.9", device=ROBOT),
        hello_3_9(update={"automatic": False}),
        hello_3_9(update=STABLE | {"available": "0.8.0"}),
        hello_3_9(update=STABLE | {"available": "0.9.0"}),
        hello_3_9(device=ROBOT | {"software": "0.8.0"}),
        hello_3_9(update=STABLE | {"channel": "beta"}),
    ],
    ids=[
        "3.8",
        "no update",
        "no channel",
        "reported available",
        "a newer available",
        "on the release",
        "a channel the cloud does not read",
    ],
)
async def test_a_session_is_told_of_a_release_only_above_what_it_has(first: dict[str, Any]) -> None:
    store = Store()
    replica = links(store, releases=Releases(example("stable")))
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel, first)
    session_of(replica, channel).notice()
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 0}
    channel.gone()
    await serving


async def test_a_check_tells_the_sessions_of_the_releases_learned_since() -> None:
    store, bus, releases = Store(), Bus(), Releases()
    replica = links(store, hints=bus, releases=releases, check_interval=0.02)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        releases.files = Releases(example("stable")).files
        assert await channel.hear() == NOTICE
        channel.gone()
        await serving


async def test_a_session_is_told_of_what_the_channel_it_moved_to_offers() -> None:
    """A device that reports another channel in ``device.changed`` is told, at the next
    check, of what that channel offers it (Update notices)."""
    store = Store()
    replica = links(store, releases=Releases(example("stable"), example("beta")))
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel, hello_3_9())
    assert await channel.hear() == NOTICE
    channel.say({"type": "device.changed", "seq": 1, "update": STABLE | {"channel": "beta"}})
    await handled(channel, 1)
    session_of(replica, channel).notice()
    beta = {"type": "update.notice", "seq": 2, "channel": "beta", "version": "0.9.0-beta.2"}
    assert await channel.hear() == beta
    channel.gone()
    await serving


class Newer:
    """Releases that offer a newer version each time they are asked."""

    def __init__(self) -> None:
        self.offered = 0

    def announced(self, *_: Any) -> str:
        self.offered += 1
        return f"0.{self.offered}.0"

    def notes(self, *_: Any) -> None:
        return None


async def test_a_session_keeps_the_versions_it_told_of_as_it_pauses_up_to_a_bound() -> None:
    store, records = Store(), Records()
    replica = links(store, records=records, releases=Newer())
    opening = held(store)
    channel = Channel()
    serving, _ = await opened(replica, opening, channel, hello_3_9())
    session = session_of(replica, channel)
    for _ in range(NOTICED):
        session.notice()
    channel.gone()
    await serving
    assert records.held[opening.device_id].record.noticed == tuple(
        f"0.{each}.0" for each in range(2, NOTICED + 2)
    )


async def test_a_resumed_session_is_not_told_again_of_a_release() -> None:
    store, records, bus = Store(), Records(), Bus()
    replica = links(store, hints=bus, records=records, releases=Releases(example("stable")))
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        serving, answer = await opened(replica, opening, first, hello_3_9())
        assert await first.hear() == NOTICE
        first.gone()
        await serving
        resume = {"session": answer["session"], "received": 1}
        serving, answer = await opened(replica, opening, second, hello_3_9(resume=resume))
        assert answer["resumed"] is True
        second.say({"type": "ping", "received": 1})
        assert await second.hear() == {"type": "pong", "received": 0}
        second.gone()
        await serving


class Relay:
    """One replica's end of ``wire``, which carries the update requests at once to every
    replica on it, and each answer to the one that asked: what a replica hears waits for it
    to listen. ``answered`` has the replies that this one sent."""

    def __init__(self, wire: list[Relay] | None = None) -> None:
        self.address = uuid.uuid7()
        self._wire = [] if wire is None else wire
        self._wire.append(self)
        self.heard: asyncio.Queue[Relayed | Answered] = asyncio.Queue()
        self.answered: list[Replied] = []

    async def ask(self, relayed: Relayed) -> None:
        for relay in self._wire:
            relay.heard.put_nowait(relayed)

    async def answer(self, relayed: Relayed, replied: Replied) -> None:
        self.answered.append(replied)
        for relay in self._wire:
            if relay.address == relayed.asker:
                relay.heard.put_nowait(Answered(relayed.id, replied))

    async def listen(self) -> AsyncIterator[Relayed | Answered]:
        while True:
            yield await self.heard.get()


async def timed_out(asking: Awaitable[Replied]) -> None:
    """Await ``asking``, which times out, within a bound of the test's own: a wait that
    never timed out would hang the test instead of failing it."""
    async with asyncio.timeout(5):
        with pytest.raises(DeviceTimedOut):
            await asking


def asked(replica: Links, channel: Channel, request: dict[str, Any]) -> asyncio.Task[Replied]:
    """Ask ``replica``, as the app would, to relay ``request`` to the device whose session
    ``channel`` holds."""
    session = session_of(replica, channel)
    update = DeviceRequest(**request)
    return asyncio.create_task(replica.ask(session.device_id, session.connection, update))


INSTALL_0_8 = {"type": "update.install", "version": "0.8.0"}


async def test_the_update_requests_example_runs_as_it_says() -> None:
    """The cloud link's example of a release noticed, then of requests from the app: each
    carried to the device, and its answer back (Update notices, Update requests)."""
    run = Example("update-requests.json")
    store, bus = Store(), Bus()
    releases = Releases(example("stable"), example("beta"))
    replica = links(store, hints=bus, releases=releases)
    opening = held(store)
    first, second = Channel(), Channel()

    async def ask(channel: Channel, request: int, answer: int, reply: Reply) -> None:
        asking = asked(replica, channel, run.cloud(request))
        run.check(await channel.hear(), request)
        channel.say(run.device(answer))
        assert await asking == Replied(reply, sent=True)
        if reply is Reply.CHANGED:
            # Kept before the app reads the device again.
            assert store.reports[-1] == UpdateReport.read(run.device(answer)["update"])

    async def hello_on(channel: Channel, index: int) -> None:
        run.check(await channel.hear(), index)

    async with running(replica, heard=bus):
        serving = asyncio.create_task(replica.serve(first, opening))  # type: ignore[arg-type]
        first.say(run.device(0))
        await hello_on(first, 1)
        run.check(await first.hear(), 2)
        first.say(run.device(3))
        await handled(first, 1)
        await ask(first, 4, 5, Reply.CHANGED)
        await ask(first, 6, 7, Reply.CHANGED)
        first.say(run.device(8))
        await serving
        serving = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(run.device(9))
        await hello_on(second, 10)
        await ask(second, 11, 12, Reply.CHANGED)
        second.say(run.device(13))
        await handled(second, 2)
        reports = len(store.reports)
        await ask(second, 14, 15, Reply.UPDATE_UNAVAILABLE)
        assert len(store.reports) == reports
        await ask(second, 16, 17, Reply.CHANGED)
        await ask(second, 18, 19, Reply.UNKNOWN_CHANNEL)
        await ask(second, 20, 21, Reply.CHANGED)
        await ask(second, 22, 23, Reply.CHANGED)
        await ask(second, 24, 25, Reply.CHANGED)
        await ask(second, 26, 27, Reply.UPDATE_IN_PROGRESS)
        second.gone()
        await serving


@pytest.mark.parametrize(
    ("code", "reply"),
    [
        ("update_unavailable", Reply.UPDATE_UNAVAILABLE),
        ("update_in_progress", Reply.UPDATE_IN_PROGRESS),
        ("unknown_channel", Reply.UNKNOWN_CHANNEL),
        ("not_supported", Reply.UNSUPPORTED),
        ("internal", Reply.FAILED),
        ("rate_limited", Reply.FAILED),
    ],
)
async def test_a_device_s_error_is_the_reply(code: str, reply: Reply) -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        asking = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        channel.say({"type": "error", "seq": 1, "reply_to": 1, "code": code, "message": "no"})
        assert await asking == Replied(reply, sent=True)
        channel.gone()
        await serving


async def test_updates_that_answer_a_request_and_cannot_be_kept_fail_it() -> None:
    store, bus = Store(), Bus()

    async def failing() -> None:
        raise RuntimeError("the database is gone")

    store.reporting = failing
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        asking = asked(replica, channel, INSTALL_0_8)
        await channel.hear()
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": STABLE})
        assert await asking == Replied(Reply.FAILED, sent=True)
        answer = await channel.hear()
        assert (answer["type"], answer["reply_to"], answer["code"]) == ("error", 1, "internal")
        channel.gone()
        await serving


@pytest.mark.parametrize(
    "first",
    [hello_3_9(protocol="3.8"), hello(protocol="3.9", device=ROBOT)],
    ids=["3.8", "no update"],
)
async def test_a_session_that_takes_no_request_is_not_sent_one(first: dict[str, Any]) -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, first)
        assert await asked(replica, channel, INSTALL_0_8) == Replied(Reply.UNSUPPORTED, sent=False)
        channel.say({"type": "ping", "received": 0})
        assert await channel.hear() == {"type": "pong", "received": 0}
        channel.gone()
        await serving


def relayed(session: Any) -> Relayed:
    """A request to ``session``'s device, from a replica of the tests' own."""
    request = DeviceRequest(INSTALL, "0.8.0")
    return Relayed(uuid.uuid7(), session.device_id, session.connection, request, uuid.uuid7())


async def test_a_session_takes_requests_only_while_it_is_open() -> None:
    store, presence = Store(), Arrival()
    replica = links(store, presence)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(hello_3_9())
    async with asyncio.timeout(5):
        await presence.arriving.wait()
    session = session_of(replica, channel)
    # Held, before the cloud's hello.
    assert session.ask(relayed(session)) is Reply.NOT_CONNECTED
    presence.go.set()
    assert (await channel.hear())["type"] == "hello"
    assert session.ask(relayed(session)) is None
    assert (await channel.hear())["type"] == "update.install"
    session.end("revoked")
    assert session.ask(relayed(session)) is Reply.NOT_CONNECTED
    assert await channel.hear() == {"type": "bye", "reason": "revoked"}
    await serving


async def test_a_session_that_pauses_takes_no_request_as_it_handles_the_last() -> None:
    store, records, bus = Store(), Records(), Bus()
    replica = links(store, hints=bus, records=records)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        session = session_of(replica, channel)
        held_up = HeldUp(session)
        channel.say({"type": "device.changed", "seq": 1})
        await held_up.handling.wait()
        channel.gone()
        await until(lambda: session._halted)
        assert session.ask(relayed(session)) is Reply.NOT_CONNECTED
        held_up.go.set()
        await serving


async def test_a_session_the_cloud_failed_takes_no_request() -> None:
    store = Store()
    replica = links(store)
    channel = Failing(2)
    serving, _ = await opened(replica, held(store), channel, hello_3_9())
    session = session_of(replica, channel)
    # Its next frame fails.
    channel.say({"type": "ping", "received": 0})
    assert await channel.hear() == {"type": "pong", "received": 0}
    assert await channel.hear() == {"type": "bye", "reason": "error"}
    await serving
    assert session.ask(relayed(session)) is Reply.NOT_CONNECTED


async def test_a_request_goes_to_the_replica_that_holds_the_session() -> None:
    store, presence, bus, wire = Store(), Presence(), Bus(), []
    here = links(store, presence, bus, relay=Relay(wire))
    there = links(store, presence, bus, relay=Relay(wire))
    channel = Channel()
    async with running(here, there, heard=bus):
        serving, _ = await opened(here, held(store), channel, hello_3_9())
        session = session_of(here, channel)
        request = DeviceRequest(INSTALL, "0.8.0")
        asking = asyncio.create_task(there.ask(session.device_id, session.connection, request))
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": STABLE})
        assert await asking == Replied(Reply.CHANGED, sent=True)
        assert there._replies == {}
        # Its own answered once, as it came.
        channel.say({"type": "device.changed", "seq": 2, "reply_to": 1, "update": STABLE})
        await handled(channel, 2)
        assert wire[0].answered == [Replied(Reply.CHANGED, sent=True)]
        assert wire[1].answered == []
        channel.gone()
        await serving


async def test_a_request_to_a_connection_held_nowhere_times_out() -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus, answer_timeout=0.05)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        session = session_of(replica, channel)
        request = DeviceRequest(INSTALL, "0.8.0")
        await timed_out(replica.ask(session.device_id, uuid.uuid7(), request))
        assert replica._replies == {}
        channel.say({"type": "ping", "received": 0})
        assert await channel.hear() == {"type": "pong", "received": 0}
        channel.gone()
        await serving


async def test_requests_in_flight_are_each_answered_by_their_own_reply() -> None:
    """A request asked while another waits keeps the other's asker waiting for its answer:
    the device answers each by its ``reply_to``, in any order (Update requests)."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        first = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        second = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 2}
        busy = {"type": "error", "seq": 1, "reply_to": 2, "code": "update_in_progress"}
        channel.say(busy | {"message": "an install is in progress"})
        assert await second == Replied(Reply.UPDATE_IN_PROGRESS, sent=True)
        channel.say({"type": "device.changed", "seq": 2, "reply_to": 1, "update": STABLE})
        assert await first == Replied(Reply.CHANGED, sent=True)
        channel.gone()
        await serving


async def test_an_answer_heard_as_its_asker_stops_waiting_is_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An answer heard once its asker stopped waiting, before the asker let go of the wait,
    is dropped, and the replica goes on hearing the requests."""
    store, bus, relay = Store(), Bus(), Relay()
    replica = links(store, hints=bus, relay=relay)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        asking = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        [waiting] = replica._replies
        # Cancelling the asker cancels its wait at once, and the asker lets go of it at its
        # next step, which comes after the replica's, which hears the answer.
        relay.heard.put_nowait(Answered(waiting, Replied(Reply.CHANGED, sent=True)))
        asking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asking
        later = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 2}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 2, "update": STABLE})
        assert await later == Replied(Reply.CHANGED, sent=True)
        channel.gone()
        await serving
    assert not [
        each
        for each in caplog.records
        if each.msg == "the update requests cannot be heard: those asked meanwhile time out"
    ]


async def test_an_answer_too_late_for_its_request_still_reports_the_updates() -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus, answer_timeout=0.05)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        await timed_out(asked(replica, channel, INSTALL_0_8))
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        later = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 2}
        # The first's asker no longer waits.
        assert list(session_of(replica, channel)._asked) == [2]
        late = STABLE | {"install": {"version": "0.8.0", "state": "waiting"}}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": late})
        await handled(channel, 1)
        assert store.reports == [UpdateReport.read(late)]
        await timed_out(later)
        channel.gone()
        await serving


class Unanswering(Relay):
    async def answer(self, relayed: Relayed, reply: Reply) -> None:
        raise RuntimeError("for the test")


async def test_a_reply_that_cannot_be_relayed_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus, relay=Unanswering(), answer_timeout=0.05)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello(protocol="3.9"))
        await timed_out(asked(replica, channel, INSTALL_0_8))
        channel.gone()
        await serving
    [record] = [
        each
        for each in caplog.records
        if each.msg == "an update request's reply could not be relayed: its asker stops waiting"
    ]
    assert record.exc_info is not None


class Deafening(Relay):
    """A relay whose first listening fails."""

    def __init__(self) -> None:
        super().__init__()
        self.listened = 0

    async def listen(self) -> AsyncIterator[Relayed | Answered]:
        self.listened += 1
        if self.listened == 1:
            raise RuntimeError("for the test")
        async for heard in super().listen():
            yield heard


async def test_a_replica_listens_again_for_the_requests_after_a_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, bus, relay = Store(), Bus(), Deafening()
    replica = links(store, hints=bus, relay=relay, check_interval=0.02)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_9())
        await until(lambda: relay.listened == 2)
        asking = asked(replica, channel, INSTALL_0_8)
        assert await channel.hear() == INSTALL_0_8 | {"seq": 1}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": STABLE})
        assert await asking == Replied(Reply.CHANGED, sent=True)
        channel.gone()
        await serving
    [record] = [
        each
        for each in caplog.records
        if each.msg == "the update requests cannot be heard: those asked meanwhile time out"
    ]
    assert record.exc_info is not None


# A device that lost its data (since 3.12).

DEFAULTS = {"channel": "stable", "channels": ["stable", "beta"], "automatic": True}
BOTH = ["channel", "automatic"]
# DEFAULTS, as the owner's.
DEFAULTS_CHOSEN = Choices("stable", True)


def hello_3_12(update: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return hello(**({"protocol": "3.12", "device": ROBOT, "update": update} | changes))


async def answered_hello(replica: Links, opening: Opening, first: dict[str, Any]) -> dict[str, Any]:
    """The cloud's hello to ``first``, whose connection then closes."""
    channel = Channel()
    serving, answer = await opened(replica, opening, channel, first)
    channel.gone()
    await serving
    return answer


async def test_the_lost_data_example_runs_as_it_says() -> None:
    run = Example("lost-data.json")
    store = Store()
    replica = links(store)
    opening = held(store)
    # Before it lost its data: its owner's beta, and automatic updates off.
    chosen = DEFAULTS | {"channel": "beta", "automatic": False}
    assert "choices" not in await answered_hello(replica, opening, hello_3_12(chosen))
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(0))
    run.check(said, 1)
    channel.say(run.device(2))
    await handled(channel, 1)
    assert store.reports == [UpdateReport.read(run.device(2)["update"])]
    channel.gone()
    await serving
    # "the cloud keeps beta and off as before; a later hello names none, and gets no choices".
    assert store.chosen[opening.device_id] == Choices("beta", False)
    later = hello_3_12(run.device(2)["update"])
    assert "choices" not in await answered_hello(replica, opening, later)


async def test_the_fallback_example_runs_as_it_says() -> None:
    """The cloud keeps no choice of a device that named each as a default, so that its hello
    gives none; and it relays the retry of the version that the device left."""
    run = Example("fallback.json")
    store, bus = Store(), Bus()
    replica = links(store, hints=bus, releases=Releases(example("stable")))
    channel = Channel()
    async with running(replica, heard=bus):
        serving, said = await opened(replica, held(store), channel, run.device(0))
        run.check(said, 1)
        asking = asked(replica, channel, run.cloud(2))
        run.check(await channel.hear(), 2)
        channel.say(run.device(3))
        assert await asking == Replied(Reply.CHANGED, sent=True)
        [report] = store.reports
        assert report.fields() == {
            name: value
            for name, value in run.device(3)["update"].items()
            if name != "defaults"  # which the app does not read
        }
        channel.gone()
        await serving


# An update under way (since 3.13).


def and_so_on(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The device's messages that the example leaves out where it says "and so on": one for
    each whole percent between two that it gives, numbered in turn."""
    filled: list[dict[str, Any]] = []
    for step in steps:
        before = filled[-1]["message"] if filled else {}
        message = step["message"]
        gap = range(before.get("seq", 0) + 1, message.get("seq", 0))
        if gap:
            given = before["update"]["install"]
            assert given["state"] == message["update"]["install"]["state"]
            assert message["update"]["install"]["progress"] - given["progress"] == len(gap) + 1
            for each, seq in enumerate(gap, start=1):
                install = given | {"progress": given["progress"] + each}
                update = before["update"] | {"install": install}
                filled.append(
                    {"from": "device", "message": before | {"seq": seq, "update": update}}
                )
        filled.append(step)
    return filled


async def test_the_update_example_runs_as_it_says() -> None:
    """The cloud keeps each update that the device reports, as it comes: it counts no
    progress, and checks no order of the states, which go back to waiting on a pause and count
    from 0 again as the install starts (the cloud link 3.13, examples/update.json)."""
    run = Example("update.json")
    run.steps = and_so_on(run.steps)
    store = Store()
    replica = links(store)
    opening = held(store)
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(0))
    run.check(said, 1)
    changes = [index for index, step in enumerate(run.steps) if "seq" in step["message"]]
    for index in changes:
        # One at a time, as a device sends them over minutes.
        channel.say(run.device(index))
        await handled(channel, run.device(index)["seq"])
    assert store.reports == [UpdateReport.read(run.device(index)["update"]) for index in changes]
    bye = changes[-1] + 1
    channel.say(run.device(bye))
    await serving
    assert channel.closed == 1000
    # Its next session names the new version, and no install.
    second = Channel()
    serving, said = await opened(replica, opening, second, run.device(bye + 1))
    run.check(said, bye + 2)
    second.gone()
    await serving


async def test_the_update_hello_example_runs_as_it_says() -> None:
    """A device that downloads first connects again in the middle of its download: the cloud
    keeps its hello's update as it comes, without progress, then the progress that its reports
    give in the session of 3.14 (the cloud link 3.14, examples/update-hello.json). The
    example's second session is a cloud of 3.12's, as its operators took it back to the
    release before: that release's code, not this one."""
    run = Example("update-hello.json")
    store = Store()
    replica = links(store)
    opening = held(store)
    # The session that it asks to resume, which the cloud no longer holds.
    run.sessions[run.steps[0]["message"]["resume"]["session"]] = str(uuid.uuid7())
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(0))
    run.check(said, 1)
    # As the registry keeps it and the app reads it: the download, without a percentage.
    [described] = store.described
    assert described is not None and described.fields() == run.device(0)["update"]
    # Then each whole percent, "and so on, up to 55", as the example's note says.
    given = run.device(3)
    install = given["update"]["install"]
    reports = [run.device(2), given]
    for progress in range(install["progress"] + 1, 55 + 1):
        update = given["update"] | {"install": install | {"progress": progress}}
        reports.append(given | {"seq": reports[-1]["seq"] + 1, "update": update})
    for report in reports:
        # Each once the one before is handled, as a device sends them over minutes.
        channel.say(report)
        await handled(channel, report["seq"])
    assert [each.fields() for each in store.reports] == [report["update"] for report in reports]
    assert [each.install and each.install.progress for each in store.reports] == [*range(40, 56)]
    channel.gone()
    await serving


# Installs with progress in a state that it does not measure: in a session of 3.13 or later,
# only downloading and installing carry it, as 3.14 first writes, but a device of 3.13 may
# have sent these.
UNMEASURED = [
    {"version": "0.8.0", "state": "waiting", "waiting_for": "idle", "progress": 40},
    {"version": "0.8.0", "state": "restarting", "progress": 100},
    {"version": "0.8.0", "state": "failed", "progress": 40, "error": "install_failed"},
]


@pytest.mark.parametrize(
    "protocol", [pytest.param("3.13", id="3.13"), pytest.param(f"3.{MINOR}", id="its own")]
)
@pytest.mark.parametrize("install", UNMEASURED)
async def test_progress_with_a_state_that_it_does_not_measure_is_kept_as_it_comes(
    protocol: str, install: dict[str, Any]
) -> None:
    """The cloud refuses none, in a hello or a report: a minor may not refuse what a device of
    a minor before may send (the cloud link 3.14, Updates; ai-platform's dev log,
    2026-12-23)."""
    store = Store()
    replica = links(store)
    update = DEFAULTS | {"install": install}
    channel = Channel()
    first = hello(protocol=protocol, device=ROBOT, update=update)
    serving, said = await opened(replica, held(store), channel, first)
    assert said["protocol"] == protocol
    channel.say({"type": "device.changed", "seq": 1, "update": update})
    await handled(channel, 1)
    [described] = store.described
    assert described is not None and described.fields() == update
    assert [each.fields() for each in store.reports] == [update]
    channel.gone()
    await serving


@pytest.mark.parametrize(
    ("kept", "named", "given"),
    [
        pytest.param(Choices("beta", False), BOTH, {"channel": "beta", "automatic": False}),
        pytest.param(Choices("beta", False), ["channel"], {"channel": "beta"}),
        pytest.param(Choices("beta", False), ["automatic"], {"automatic": False}),
        pytest.param(Choices("beta", False), [], None),
        pytest.param(Choices("beta", False), None, None),
        pytest.param(Choices("beta", None), BOTH, {"channel": "beta"}),
        pytest.param(Choices(None, False), BOTH, {"automatic": False}),
        pytest.param(Choices("beta", None), ["automatic"], None),
        pytest.param(Choices(None, False), ["channel"], None),
        pytest.param(Choices(), BOTH, None),
        # A choice of a later version, which this cloud does not keep.
        pytest.param(Choices("beta", False), ["phase"], None),
    ],
)
async def test_a_hello_gets_back_the_choices_that_it_names_and_the_cloud_keeps(
    kept: Choices, named: list[str] | None, given: dict[str, Any] | None
) -> None:
    store = Store()
    replica = links(store)
    opening = held(store)
    store.chosen[opening.device_id] = kept
    update = DEFAULTS if named is None else DEFAULTS | {"defaults": named}
    answer = await answered_hello(replica, opening, hello_3_12(update))
    assert answer.get("choices") == (None if given is None else {"update": given})
    # What it names is never its owner's, and what it does not name is.
    named = named or []
    assert store.chosen[opening.device_id] == Choices(
        kept.channel if "channel" in named else "stable",
        kept.automatic if "automatic" in named else True,
    )


async def test_a_device_changed_that_names_a_choice_leaves_the_owner_s() -> None:
    store = Store()
    replica = links(store)
    opening = held(store)
    channel = Channel()
    first = hello_3_12(DEFAULTS | {"channel": "beta", "defaults": ["automatic"]})
    serving, _ = await opened(replica, opening, channel, first)
    kept = store.chosen[opening.device_id]
    assert kept == Choices("beta", None)
    for seq, update, chosen in (
        (1, DEFAULTS | {"defaults": BOTH}, kept),
        # The owner turns its automatic updates off: the device holds that choice.
        (2, DEFAULTS | {"automatic": False, "defaults": ["channel"]}, Choices("beta", False)),
        (3, DEFAULTS | {"automatic": False}, Choices("stable", False)),
    ):
        channel.say({"type": "device.changed", "seq": seq, "update": update})
        await handled(channel, seq)
        assert store.chosen[opening.device_id] == chosen
    channel.gone()
    await serving


@pytest.mark.parametrize("changed", [False, True], ids=["its hello", "its device.changed"])
async def test_a_report_below_3_12_gives_the_owner_s_choices(changed: bool) -> None:
    """Whatever it names: "a report of a session below 3.12 names nothing, so each of its
    choices is the owner's"."""
    store = Store()
    replica = links(store)
    opening = held(store)
    lost = DEFAULTS | {"defaults": BOTH}
    # 3.12, whose owner chose; then 3.11, in which the device lost its data.
    chosen = DEFAULTS | {"channel": "beta", "automatic": False}
    await answered_hello(replica, opening, hello_3_12(chosen))
    channel = Channel()
    first = hello_3_12(chosen if changed else lost, protocol="3.11")
    serving, answer = await opened(replica, opening, channel, first)
    assert answer["protocol"] == "3.11"
    assert "choices" not in answer
    if changed:
        channel.say({"type": "device.changed", "seq": 1, "update": lost})
        await handled(channel, 1)
    channel.gone()
    await serving
    # Then 3.12: it gets what it last had in 3.11, and nothing of before.
    answer = await answered_hello(replica, opening, hello_3_12(lost))
    assert answer["choices"] == {"update": {"channel": "stable", "automatic": True}}


@pytest.mark.parametrize(("minor", "given"), [(12, True), (11, False)])
async def test_a_resumed_session_gets_the_choices_back_from_3_12(minor: int, given: bool) -> None:
    """A device of 3.12 may resume a session that a cloud of 3.11 began, which stays one of
    3.11: it gets no choices, and what its hello names is still not its owner's."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    store.chosen[opening.device_id] = Choices("beta", False)
    lost = hello_3_12(DEFAULTS | {"defaults": BOTH})
    session = (await answered_hello(replica, opening, lost))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=minor)
    again = lost | {"resume": {"session": session, "received": 0}}
    answer = await answered_hello(replica, opening, again)
    assert (answer["resumed"], answer["protocol"]) == (True, f"3.{minor}")
    choices = {"update": {"channel": "beta", "automatic": False}}
    assert answer.get("choices") == (choices if given else None)
    assert store.chosen[opening.device_id] == Choices("beta", False)


@pytest.mark.parametrize(
    ("minor", "chosen"),
    [
        pytest.param(12, Choices("beta", True), id="3.12"),
        pytest.param(11, DEFAULTS_CHOSEN, id="3.11"),
    ],
)
async def test_a_resumed_session_s_device_changed_counts_by_the_session_s_version(
    minor: int, chosen: Choices
) -> None:
    """A device of 3.12 that resumes a session of 3.11: "each `device.changed` of that session
    names nothing, whether it carries `defaults` or not, so each choice that it reports is kept
    as the owner's" (What the cloud keeps); in a session of 3.12, what it names is not."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    store.chosen[opening.device_id] = Choices("beta", False)
    lost = hello_3_12(DEFAULTS | {"defaults": BOTH})
    session = (await answered_hello(replica, opening, lost))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=minor)
    channel = Channel()
    again = lost | {"resume": {"session": session, "received": 0}}
    serving, answer = await opened(replica, opening, channel, again)
    assert (answer["resumed"], answer["protocol"]) == (True, f"3.{minor}")
    # Its hello named both, so the cloud still keeps its owner's.
    assert store.chosen[opening.device_id] == Choices("beta", False)
    changed = DEFAULTS | {"defaults": ["channel"]}
    channel.say({"type": "device.changed", "seq": 1, "update": changed})
    if minor < 12:
        # Of 3.11, below both sides: it ends once quiet, which is after its device.changed.
        await quieted(channel)
    else:
        await handled(channel, 1)
    assert store.chosen[opening.device_id] == chosen
    channel.gone()
    await serving


async def test_the_resume_older_version_example_runs_as_it_says() -> None:
    """A device of 3.12 resumes a session that a cloud of 3.11 began: the cloud's hello is of
    3.11, without the choices that it keeps, and the reports of the session name nothing."""
    run = Example("resume-older-version.json")
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    # The session, which its first hello began, the same but for the resume: a cloud of 3.11
    # answered it, which kept its reports whole, handled 12 of its messages and sent it 7. The
    # cloud of 3.12 that took over its records counts stable and off as the owner's.
    first = run.steps[0]["message"]
    began = {name: value for name, value in first.items() if name != "resume"}
    session = (await answered_hello(replica, opening, began))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=11, received=12, sent=7)
    store.chosen[opening.device_id] = Choices("stable", False)
    run.sessions[first["resume"]["session"]] = session
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(0))
    run.check(said, 1)
    assert store.chosen[opening.device_id] == Choices("stable", False)
    channel.say(run.device(2))
    # Its first ping, which the example leaves out, comes after: the session, of 3.11, is
    # below both sides, and ends once quiet (the cloud link 3.18).
    await quieted(channel)
    assert store.reports[-1] == UpdateReport.read(run.device(2)["update"])
    assert store.chosen[opening.device_id] == Choices("stable", False)
    await serving


# The Drop In setting (the cloud link 3.15, ADR-0027).

OFF_BY_DEFAULT = {"on": False, "default": True}
DROP_IN_ON = {"type": "drop_in.configure", "on": True}


def hello_3_15(drop_in: dict[str, Any] | None, **changes: Any) -> dict[str, Any]:
    """A robot's hello of 3.15, with its Drop In setting ``drop_in`` unless it is None."""
    said = {"protocol": "3.15", "device": ROBOT} | ({} if drop_in is None else {"drop_in": drop_in})
    return hello(**(said | changes))


async def test_the_drop_in_example_s_setting_runs_as_it_says() -> None:
    """The cloud link's example of a Drop In, as far as its setting goes: a hello that names
    it a default, which gets none back, then its owner's change, relayed and kept (the cloud
    link 3.15, examples/drop-in.json). drop_ins/test_drop_ins.py replays it whole, its Drop
    Ins too, against a whole cloud."""
    run = Example("drop-in.json")
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    opening = held(store)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, said = await opened(replica, opening, channel, run.device(0))
        run.check(said, 1)
        assert store.drop_ins == [False]
        assert store.allowed == [tuple(run.device(0)["allowed_classes"])]
        asking = asked(replica, channel, run.cloud(2))
        run.check(await channel.hear(), 2)
        channel.say(run.device(3))
        assert await asking == Replied(Reply.CHANGED, sent=True)
        # Kept before the app reads the device again.
        assert store.drop_ins[-1] is True
        channel.gone()
        await serving


@pytest.mark.parametrize("minor", [DROP_IN_MINOR, MINOR])
async def test_a_device_gets_back_no_drop_in_setting(minor: int) -> None:
    """The cloud keeps no Drop In setting to give back, and gives none back, in a session of
    any version: a device that loses its data starts from off, since a turn-off on the device
    may never have reached the cloud (the cloud link 3.18, Drop In; PRIV-1)."""
    store = Store()
    replica = links(store)
    opening = held(store)
    for drop_in in ({"on": True}, OFF_BY_DEFAULT, {"on": False}, OFF_BY_DEFAULT):
        first = hello_3_15(drop_in, protocol=f"3.{minor}")
        assert "choices" not in await answered_hello(replica, opening, first)
    # Each as the device reported it, its default or not.
    assert store.drop_ins == [True, False, False, False]


async def test_the_update_s_choices_alone_are_given_back_to_a_device_that_takes_drop_ins() -> None:
    store = Store()
    replica = links(store)
    opening = held(store)
    store.chosen[opening.device_id] = Choices("beta", automatic=False)
    lost = DEFAULTS | {"defaults": ["channel", "automatic"]}
    answer = await answered_hello(replica, opening, hello_3_15(OFF_BY_DEFAULT, update=lost))
    assert answer["choices"] == {"update": {"channel": "beta", "automatic": False}}


@pytest.mark.parametrize(
    ("minor", "kept"),
    [pytest.param(DROP_IN_MINOR - 1, False, id="3.14"), pytest.param(MINOR, True, id="its own")],
)
async def test_a_device_s_drop_in_is_kept_from_a_session_of_3_15(minor: int, kept: bool) -> None:
    """A hello's and a device.changed's drop_in, read in a session of 3.15 or later; a cloud
    of before ignores them (the cloud link 3.15, Drop In)."""
    store = Store()
    replica = links(store)
    opening = held(store)
    channel = Channel()
    first = hello_3_15(OFF_BY_DEFAULT, protocol=f"3.{minor}")
    serving, _ = await opened(replica, opening, channel, first)
    channel.say({"type": "device.changed", "seq": 1, "drop_in": {"on": True}})
    await handled(channel, 1)
    # A default is the device's setting as well.
    channel.say({"type": "device.changed", "seq": 2, "drop_in": OFF_BY_DEFAULT})
    await handled(channel, 2)
    channel.gone()
    await serving
    assert store.drop_ins == ([False, True, False] if kept else [None])


async def test_a_device_s_allowed_classes_are_kept_as_it_reports_them() -> None:
    store = Store()
    replica = links(store)
    opening = held(store)
    channel = Channel()
    serving, _ = await opened(replica, opening, channel, hello_3_15(None))
    channel.say({"type": "device.changed", "seq": 1, "allowed_classes": ["informational"]})
    await handled(channel, 1)
    channel.gone()
    await serving
    assert store.allowed == [tuple(hello()["allowed_classes"]), ("informational",)]
    assert store.drop_ins == [None]


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(hello_3_15(None, update=DEFAULTS), id="no drop_in"),
        pytest.param(hello_3_15({"on": True}, protocol=f"3.{DROP_IN_MINOR - 1}"), id="3.14"),
    ],
)
async def test_drop_in_configure_reaches_only_a_device_that_takes_drop_ins(
    first: dict[str, Any],
) -> None:
    """Only in a session of 3.15 or later, to a device whose hello carries drop_in (the cloud
    link 3.15, Drop In): any other is answered unsupported, and is sent nothing."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, first)
        assert await asked(replica, channel, DROP_IN_ON) == Replied(Reply.UNSUPPORTED, sent=False)
        channel.gone()
        await serving
    assert channel.sent.empty()


async def test_a_drop_in_device_that_reports_no_updates_takes_no_update_request() -> None:
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_15(OFF_BY_DEFAULT))
        assert await asked(replica, channel, INSTALL_0_8) == Replied(Reply.UNSUPPORTED, sent=False)
        channel.gone()
        await serving
    assert channel.sent.empty()


async def test_an_answer_needs_the_part_that_its_request_asked_of() -> None:
    """A device.changed that answers a request carries the part that it changed, drop_in for
    drop_in.configure and update for an update's (the cloud link 3.15): one without it is no
    answer the cloud can give back, and the app is told of a failure. A device that takes
    none answers not_supported."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    first = hello_3_15(OFF_BY_DEFAULT, update=DEFAULTS)
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, first)
        asking = asked(replica, channel, DROP_IN_ON)
        assert await channel.hear() == DROP_IN_ON | {"seq": 1}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": DEFAULTS})
        assert await asking == Replied(Reply.FAILED, sent=True)
        asking = asked(replica, channel, {"type": "update.configure", "automatic": False})
        assert (await channel.hear())["seq"] == 2
        channel.say({"type": "device.changed", "seq": 2, "reply_to": 2, "drop_in": {"on": True}})
        assert await asking == Replied(Reply.FAILED, sent=True)
        asking = asked(replica, channel, DROP_IN_ON)
        assert (await channel.hear())["seq"] == 3
        refusal = {"type": "error", "seq": 3, "reply_to": 3, "code": "not_supported"}
        channel.say(refusal | {"message": "no Drop In here"})
        assert await asking == Replied(Reply.UNSUPPORTED, sent=True)
        channel.gone()
        await serving


async def test_a_session_of_3_14_resumed_by_a_hello_of_3_15_takes_no_drop_in_configure() -> None:
    """A session keeps the minor that it began with (Resuming a session): one of 3.14 that a
    device of 3.15 resumes, whose hello carries drop_in, is sent no drop_in.configure, which
    the cloud link 3.15 sends only in a session of 3.15 or later, and the cloud answers
    unsupported, which the app reads as drop_in_unavailable."""
    store, bus, records = Store(), Bus(), Records()
    replica = links(store, hints=bus, records=records)
    opening = held(store)
    began = hello_3_15(OFF_BY_DEFAULT)
    session = (await answered_hello(replica, opening, began))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=DROP_IN_MINOR - 1)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, said = await opened(replica, opening, channel, resuming(session, 0, **began))
        assert (said["resumed"], said["protocol"]) == (True, f"3.{DROP_IN_MINOR - 1}")
        # The hello is read by its own minor, and the registry then forgets its drop_in, which
        # a session of 3.14 does not carry (the cloud link 3.18, A resuming hello).
        assert store.drop_ins[-1] is False
        assert store.sessions[-1] == ((3, DROP_IN_MINOR - 1), Carried(True, False, False))
        assert await asked(replica, channel, DROP_IN_ON) == Replied(Reply.UNSUPPORTED, sent=False)
        channel.gone()
        await serving
    assert channel.sent.empty()


# Opening set-up (the cloud link 3.16, ADR-0029).

SETUP_OPEN = {"type": "setup.open"}


def hello_3_16(setup: bool | None, **changes: Any) -> dict[str, Any]:
    """A robot's hello of 3.16, whose setup says ``setup`` unless it is None."""
    said = {"protocol": "3.16", "device": ROBOT}
    return hello(**(said | ({} if setup is None else {"setup": {"open": setup}}) | changes))


async def test_the_setup_open_example_runs_as_it_says() -> None:
    """The cloud link's example of a request to open set-up, relayed and answered, then again
    while set-up is open, then set-up closing on the device (the cloud link 3.16,
    examples/setup-open.json)."""
    run = Example("setup-open.json")
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, said = await opened(replica, held(store), channel, run.device(0))
        run.check(said, 1)
        assert store.setups == [False]
        for request, answer in ((2, 3), (4, 5)):
            asking = asked(replica, channel, run.cloud(request))
            run.check(await channel.hear(), request)
            channel.say(run.device(answer))
            assert await asking == Replied(Reply.CHANGED, sent=True)
            # Kept before the app reads the device again.
            assert store.setups[-1] is True
        channel.say(run.device(6))
        await handled(channel, 3)
        assert store.setups == [False, True, True, False]
        channel.gone()
        await serving


@pytest.mark.parametrize(
    ("minor", "kept"),
    [pytest.param(SETUP_MINOR - 1, False, id="3.15"), pytest.param(MINOR, True, id="its own")],
)
async def test_a_device_s_setup_is_kept_from_a_session_of_3_16(minor: int, kept: bool) -> None:
    """A hello's and a device.changed's setup, read in a session of 3.16 or later; a cloud of
    before ignores them (the cloud link 3.16, Opening set-up)."""
    store = Store()
    replica = links(store)
    channel = Channel()
    first = hello_3_16(False, protocol=f"3.{minor}")
    serving, _ = await opened(replica, held(store), channel, first)
    channel.say({"type": "device.changed", "seq": 1, "setup": {"open": True}})
    await handled(channel, 1)
    channel.gone()
    await serving
    assert store.setups == ([False, True] if kept else [None])


@pytest.mark.parametrize(
    "first",
    [
        pytest.param(hello_3_16(None, update=DEFAULTS), id="no setup"),
        pytest.param(hello_3_16(False, protocol=f"3.{SETUP_MINOR - 1}"), id="3.15"),
    ],
)
async def test_setup_open_reaches_only_a_device_that_opens_set_up_on_request(
    first: dict[str, Any],
) -> None:
    """Only in a session of 3.16 or later, to a device whose latest hello carries setup (the
    cloud link 3.16, Opening set-up): any other is answered unsupported, and is sent nothing."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, first)
        assert await asked(replica, channel, SETUP_OPEN) == Replied(Reply.UNSUPPORTED, sent=False)
        channel.gone()
        await serving
    assert channel.sent.empty()


async def test_a_setup_open_answer_needs_setup_and_a_refusal_is_told_apart() -> None:
    """A device.changed that answers setup.open carries setup, and one that answers an update
    request update: one without it is no answer that the cloud can give back. A device that
    does not open set-up on request answers not_supported, and any other code is a failure
    (the cloud link 3.16, Opening set-up; Errors)."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    first = hello_3_16(False, update=DEFAULTS)
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, first)
        asking = asked(replica, channel, SETUP_OPEN)
        assert await channel.hear() == SETUP_OPEN | {"seq": 1}
        channel.say({"type": "device.changed", "seq": 1, "reply_to": 1, "update": DEFAULTS})
        assert await asking == Replied(Reply.FAILED, sent=True)
        asking = asked(replica, channel, {"type": "update.configure", "automatic": False})
        assert (await channel.hear())["seq"] == 2
        channel.say({"type": "device.changed", "seq": 2, "reply_to": 2, "setup": {"open": True}})
        assert await asking == Replied(Reply.FAILED, sent=True)
        refusals = ((3, "not_supported", Reply.UNSUPPORTED), (4, "busy", Reply.FAILED))
        for seq, code, reply in refusals:
            asking = asked(replica, channel, SETUP_OPEN)
            assert (await channel.hear())["seq"] == seq
            refusal = {"type": "error", "seq": seq, "reply_to": seq, "code": code}
            channel.say(refusal | {"message": "no set-up on request here"})
            assert await asking == Replied(reply, sent=True)
        channel.gone()
        await serving


async def test_a_device_changed_that_carries_setup_replaces_the_session_s() -> None:
    """A device.changed replaces the session's setup, as a resuming hello does (Resuming a
    session): once one carries it, the session takes setup.open, as the registry, which keeps
    it, shows it (the cloud link 3.16, Opening set-up; the app API 1.19)."""
    store, bus = Store(), Bus()
    replica = links(store, hints=bus)
    channel = Channel()
    async with running(replica, heard=bus):
        serving, _ = await opened(replica, held(store), channel, hello_3_16(None))
        channel.say({"type": "device.changed", "seq": 1, "setup": {"open": False}})
        await handled(channel, 1)
        assert store.setups == [None, False]
        asking = asked(replica, channel, SETUP_OPEN)
        assert await channel.hear() == SETUP_OPEN | {"seq": 1}
        channel.say({"type": "device.changed", "seq": 2, "reply_to": 1, "setup": {"open": True}})
        assert await asking == Replied(Reply.CHANGED, sent=True)
        channel.gone()
        await serving


@pytest.mark.parametrize(
    ("minor", "setup", "takes"),
    [
        pytest.param(SETUP_MINOR - 1, True, False, id="a session of 3.15"),
        pytest.param(SETUP_MINOR - 1, None, False, id="3.15, a hello without setup"),
        pytest.param(SETUP_MINOR, None, False, id="a hello without setup"),
        pytest.param(SETUP_MINOR, True, True, id="a session of 3.16"),
    ],
)
async def test_a_resumed_session_takes_setup_open_by_its_minor_and_its_latest_hello(
    minor: int, setup: bool | None, takes: bool
) -> None:
    """A session keeps the minor that it began with (Resuming a session): one of 3.15 that a
    device of 3.16 resumes is sent no setup.open, which goes only in a session of 3.16 or
    later, and the registry forgets the setup that the hello gave, which no device.changed
    of the session would change (the cloud link 3.18, A resuming hello; ai-platform's
    ADR-0035, decision 1). And a resuming hello's setup replaces the session's: one without
    it takes no setup.open."""
    store, bus, records = Store(), Bus(), Records()
    replica = links(store, hints=bus, records=records)
    opening = held(store)
    began = hello_3_16(False)
    session = (await answered_hello(replica, opening, began))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=minor)
    again = {name: value for name, value in began.items() if name != "setup"}
    if setup is not None:
        again["setup"] = {"open": setup}
    channel = Channel()
    async with running(replica, heard=bus):
        serving, said = await opened(replica, opening, channel, resuming(session, 0, **again))
        assert (said["resumed"], said["protocol"]) == (True, f"3.{minor}")
        assert store.setups == [False, setup]
        carried = Carried(True, True, minor >= SETUP_MINOR)
        began_at = ((3, SETUP_MINOR), Carried(True, True, True))
        assert store.sessions == [began_at, ((3, minor), carried)]
        if not takes:
            assert await asked(replica, channel, SETUP_OPEN) == Replied(
                Reply.UNSUPPORTED, sent=False
            )
        channel.gone()
        await serving
    assert channel.sent.empty()


# A session older than both sides (the cloud link 3.18; ai-platform's ADR-0035, decision 3).

CONFIGURE = {"type": "update.configure", "automatic": False}


async def resumed_older(
    replica: Links,
    records: Records,
    opening: Opening,
    channel: Channel,
    first: dict[str, Any],
    minor: int,
) -> tuple[asyncio.Task[None], str]:
    """The session that ``first`` began, as a cloud of ``minor`` kept it, resumed on
    ``channel`` by the same hello; and the session."""
    session = (await answered_hello(replica, opening, first))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=minor)
    serving, said = await opened(replica, opening, channel, resuming(session, 0, **first))
    assert (said["resumed"], said["protocol"]) == (True, f"3.{minor}")
    return serving, session


async def test_the_resume_older_drop_in_example_runs_as_it_says() -> None:
    """A device of 3.15 resumes a session that a cloud of 3.14 began: the registry takes none
    of its hello's drop_in, and the session ends once quiet, from the device's first ping,
    with bye newer_version; its new session, of 3.15, takes it. Then, registered again after
    a loss of its data, it gets no Drop In setting back (the cloud link 3.18, A resuming
    hello, A session older than both sides, Drop In)."""
    run = Example("resume-older-drop-in.json")
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    # The session, which its first hello began, the same but for the resume: a cloud of 3.14
    # answered it, handled 9 of its messages and sent it 5.
    first = run.steps[0]["message"]
    began = {name: value for name, value in first.items() if name != "resume"}
    session = (await answered_hello(replica, opening, began))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, minor=14, received=9, sent=5)
    run.sessions[first["resume"]["session"]] = session
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(0))
    run.check(said, 1)
    assert store.sessions[-1] == ((3, 14), Carried(True, False, False))
    channel.say(run.device(2))
    run.check(await channel.hear(), 3)
    run.check(await channel.hear(), 4)
    await serving
    assert channel.closed == 1000
    channel = Channel()
    serving, said = await opened(replica, opening, channel, run.device(5))
    run.check(said, 6)
    assert store.sessions[-1] == ((3, 15), Carried(True, True, False))
    assert store.drop_ins[-1] is True
    channel.gone()
    await serving
    # Registered again, after its data was lost: of its own registration, which the registry
    # keeps nothing of from the one before.
    again = REGISTERED + timedelta(hours=6)
    store.held[opening.device_id] = again
    said = await answered_hello(replica, Opening(opening.device_id, HOME, again), run.device(7))
    run.check(said, 8)
    assert store.drop_ins[-1] is False


@pytest.mark.parametrize(
    ("protocol", "minor", "ends"),
    [
        pytest.param(f"3.{DROP_IN_MINOR}", DROP_IN_MINOR - 1, True, id="below both"),
        pytest.param(f"3.{DROP_IN_MINOR}", DROP_IN_MINOR, False, id="the hello's"),
        pytest.param(f"3.{MINOR + 1}", MINOR, False, id="the cloud's"),
    ],
)
async def test_a_resumed_session_below_both_sides_ends_from_the_first_ping_once_quiet(
    protocol: str, minor: int, ends: bool
) -> None:
    """With bye newer_version, for good, so that the device begins a session of the newer
    version (The session, hello: A session older than both sides). A session of the
    hello's version, or of the cloud's, goes on."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    first = hello_3_15({"on": True}, protocol=protocol)
    serving, session = await resumed_older(replica, records, opening, channel, first, minor)
    if not ends:
        for _ in range(2):
            channel.say(PING)
            assert await channel.hear() == {"type": "pong", "received": 0}
        # A pong can cross a bye: the session itself says that it goes on.
        assert session_of(replica, channel).ending is None
        channel.gone()
        await serving
    else:
        await quieted(channel)
        await serving
        assert channel.closed == 1000
    said = await answered_hello(replica, opening, resuming(session, 0, **first))
    assert said["resumed"] is not ends


async def test_an_older_session_ends_once_all_before_the_first_ping_is_handled() -> None:
    """The device pings after what it sends again and the device.changed that corrects its
    hello (Resuming a session): the cloud handles all of it before it ends the session, and
    nothing ends it before that ping."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    first = hello_3_15({"on": True})
    serving, _ = await resumed_older(replica, records, opening, channel, first, DROP_IN_MINOR - 1)
    older = session_of(replica, channel)
    channel.say({"type": "device.changed", "seq": 1, "allowed_classes": ["informational"]})
    await until(lambda: older.received == 1)
    assert older.ending is None
    # One in hand, one that waits, then the first ping.
    letting = asyncio.Event()
    store.reporting = letting.wait  # type: ignore[assignment]
    channel.say({"type": "device.changed", "seq": 2, "allowed_classes": ["system"]})
    await until(lambda: older._busy)
    channel.say({"type": "device.changed", "seq": 3, "allowed_classes": ["privacy"]})
    channel.say(PING)
    assert await channel.hear() == {"type": "pong", "received": 1}
    assert older.ending is None
    letting.set()
    assert await channel.hear() == NEWER_VERSION
    await serving
    assert store.allowed[-3:] == [("informational",), ("system",), ("privacy",)]


async def test_what_comes_after_the_first_ping_may_cross_the_bye() -> None:
    """The first quiet moment counts from the device's first ping: a later one does not put
    it off, and what comes after that first ping and crosses the bye is not handled, as with
    any bye; the device's new session restates it (The session, hello: A session older than
    both sides)."""
    store, bus, records = Store(), Bus(), Records()
    replica = links(store, hints=bus, records=records, answer_timeout=0.1)
    opening = held(store)
    channel = Channel()
    first = hello_3_15(None, update=DEFAULTS)
    async with running(replica, heard=bus):
        serving, _ = await resumed_older(
            replica, records, opening, channel, first, DROP_IN_MINOR - 1
        )
        older = session_of(replica, channel)
        asking = asked(replica, channel, CONFIGURE)
        assert (await channel.hear())["type"] == "update.configure"
        channel.say(PING)
        assert await channel.hear() == {"type": "pong", "received": 0}
        letting = asyncio.Event()
        store.reporting = letting.wait  # type: ignore[assignment]
        channel.say({"type": "device.changed", "seq": 1, "allowed_classes": ["informational"]})
        await until(lambda: older._busy)
        channel.say({"type": "device.changed", "seq": 2, "allowed_classes": ["system"]})
        channel.say(PING)
        assert await channel.hear() == {"type": "pong", "received": 0}
        await timed_out(asking)
        # Its asker no longer waits, but a message is in hand.
        await until(lambda: not older._asked)
        assert older.ending is None
        letting.set()
        assert await channel.hear() == NEWER_VERSION
        await serving
    assert store.allowed[-1] == ("informational",)


@pytest.mark.parametrize("answered", [True, False], ids=["answered", "its asker stops waiting"])
async def test_an_older_session_ends_once_it_waits_on_its_device_for_no_answer(
    answered: bool,
) -> None:
    store, bus, records = Store(), Bus(), Records()
    replica = links(store, hints=bus, records=records, answer_timeout=5 if answered else 0.1)
    opening = held(store)
    channel = Channel()
    first = hello_3_15(None, update=DEFAULTS)
    async with running(replica, heard=bus):
        serving, _ = await resumed_older(
            replica, records, opening, channel, first, DROP_IN_MINOR - 1
        )
        asking = asked(replica, channel, CONFIGURE)
        seq = (await channel.hear())["seq"]
        channel.say(PING)
        assert await channel.hear() == {"type": "pong", "received": 0}
        assert session_of(replica, channel).ending is None
        if answered:
            channel.say({"type": "device.changed", "seq": 1, "reply_to": seq, "update": DEFAULTS})
            assert await asking == Replied(Reply.CHANGED, sent=True)
        else:
            await timed_out(asking)
        assert await channel.hear() == NEWER_VERSION
        await serving


@pytest.mark.parametrize("by", ["device", "cloud"])
async def test_an_older_session_ends_once_its_conversation_ends(by: str) -> None:
    """A session of 3.15, which holds conversations, that a device of 3.16 resumes: ended by
    the device's conversation.end or by the cloud's."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    first = hello_3_16(False)
    serving, _ = await resumed_older(replica, records, opening, channel, first, SETUP_MINOR - 1)
    older = session_of(replica, channel)
    conversation = uuid.uuid7()
    older.hold(conversation, None, drop_in=False)
    for _ in range(2):
        channel.say(PING)
        assert await channel.hear() == {"type": "pong", "received": 0}
    assert older.ending is None
    if by == "device":
        end = {"type": "conversation.end", "seq": 1, "conversation": str(conversation)}
        channel.say(end | {"reason": "user"})
    else:
        older.end_conversation(conversation, "user")
        assert (await channel.hear())["type"] == "conversation.end"
    assert await channel.hear() == NEWER_VERSION
    await serving


async def test_an_older_session_that_pauses_waits_for_the_next_connection_s_first_ping() -> None:
    """A pause is no quiet moment: the session stays to resume, even once the message in hand
    as it paused is handled, and the connection that resumes it waits for its own first
    ping."""
    store, records = Store(), Records()
    replica = links(store, records=records)
    opening = held(store)
    channel = Channel()
    first = hello_3_15({"on": True})
    serving, session = await resumed_older(
        replica, records, opening, channel, first, DROP_IN_MINOR - 1
    )
    older = session_of(replica, channel)
    letting = asyncio.Event()
    store.reporting = letting.wait  # type: ignore[assignment]
    channel.say({"type": "device.changed", "seq": 1, "allowed_classes": ["informational"]})
    await until(lambda: older._busy)
    channel.say(PING)
    assert await channel.hear() == {"type": "pong", "received": 0}
    channel.gone()
    await until(lambda: older._halted)
    letting.set()
    await serving
    assert channel.sent.empty()
    second = Channel()
    serving, said = await opened(replica, opening, second, resuming(session, 0, **first))
    assert (said["resumed"], said["received"]) == (True, 1)
    second.say({"type": "device.changed", "seq": 2, "allowed_classes": ["system"]})
    await until(lambda: store.allowed[-1] == ("system",))
    assert session_of(replica, second).ending is None
    await quieted(second)
    await serving


# The ends of conversations that a device sends, kept by the module that opened them.


class Keeping(Conversations):
    """Keeps each end, but fails the first ``failures``, and holds the one numbered
    ``holding``, from 1, until ``let`` is set, saying when it reached it."""

    def __init__(self, failures: int = 0, holding: int | None = None) -> None:
        super().__init__()
        self.reached, self.let = asyncio.Event(), asyncio.Event()
        self.failures, self.holding, self.calls = failures, holding, 0

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        self.calls += 1
        if self.calls == self.holding:
            self.reached.set()
            await self.let.wait()
        if self.failures:
            self.failures -= 1
            raise ConnectionError("the database is gone")
        await super().ended(device_id, conversation, reason)


async def test_an_end_that_a_session_and_the_check_keep_at_once_is_kept_once() -> None:
    """A session's end and the check's run over the ends not kept yet meet: the other run
    passes the end that one keeps, instead of keeping it again, then failing to forget it,
    which ended the check's loop (#75's CI)."""
    conversations = Keeping(holding=1)
    replica = links(Store(), conversations=conversations)
    session = SimpleNamespace(device_id=uuid.uuid7())
    conversation = uuid.uuid7()
    first = asyncio.create_task(replica.conversation_ended(session, conversation, "muted"))  # type: ignore[arg-type]
    async with asyncio.timeout(5):
        await conversations.reached.wait()
        # The check's run, which finds nothing more to keep.
        await replica._record_ends()
        conversations.let.set()
        await first
    assert conversations.kept == [(session.device_id, conversation, "muted")]


async def test_an_end_that_cannot_be_kept_is_kept_by_the_next_run(caplog) -> None:
    conversations = Keeping(failures=1)
    replica = links(Store(), conversations=conversations)
    session = SimpleNamespace(device_id=uuid.uuid7())
    failed, later = uuid.uuid7(), uuid.uuid7()
    await replica.conversation_ended(session, failed, "muted")  # type: ignore[arg-type]
    assert conversations.kept == []
    [warning] = [each for each in caplog.records if each.levelname == "WARNING"]
    assert warning.getMessage().startswith("the end of a device's conversation could not be kept")
    await replica.conversation_ended(session, later, "user")  # type: ignore[arg-type]
    assert conversations.kept == [
        (session.device_id, failed, "muted"),
        (session.device_id, later, "user"),
    ]


async def test_an_end_that_another_run_took_meanwhile_is_passed_by() -> None:
    """A run finds the next end that it would keep taken by another run meanwhile, and keeps
    it no more."""
    conversations = Keeping(failures=1, holding=2)
    replica = links(Store(), conversations=conversations)
    session = SimpleNamespace(device_id=uuid.uuid7())
    held, taken = uuid.uuid7(), uuid.uuid7()
    # One that could not be kept, which waits for the next run...
    await replica.conversation_ended(session, held, "muted")  # type: ignore[arg-type]
    # ...which keeps it, then would keep the next...
    first = asyncio.create_task(replica.conversation_ended(session, taken, "user"))  # type: ignore[arg-type]
    async with asyncio.timeout(5):
        await conversations.reached.wait()
        # ...which the check's run keeps meanwhile.
        await replica._record_ends()
        conversations.let.set()
        await first
    assert conversations.kept == [
        (session.device_id, taken, "user"),
        (session.device_id, held, "muted"),
    ]


async def test_an_end_whose_keeping_is_cancelled_is_kept_by_the_next_run() -> None:
    """A session's task, cancelled as its device leaves while it keeps an end, leaves that end
    for the check, and the cancel goes on."""
    conversations = Keeping(holding=1)
    replica = links(Store(), conversations=conversations)
    session = SimpleNamespace(device_id=uuid.uuid7())
    conversation = uuid.uuid7()
    keeping = asyncio.create_task(replica.conversation_ended(session, conversation, "user"))  # type: ignore[arg-type]
    async with asyncio.timeout(5):
        await conversations.reached.wait()
        keeping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await keeping
    assert conversations.kept == []
    await replica._record_ends()
    assert conversations.kept == [(session.device_id, conversation, "user")]


# A device's conversation.request: the conversation that the cloud opens for it, and why
# not (Conversations, Opening one).

OPENED = Opened("wss://media.cloud.example", "a-token")


def request(conversation: UUID, seq: int = 1, **changes: Any) -> dict[str, Any]:
    """A device's conversation.request for ``conversation``."""
    return {
        "type": "conversation.request",
        "seq": seq,
        "conversation": str(conversation),
        "trigger": "wake_word",
        "context": {"battery": 82.0, "charging": False},
        **changes,
    }


def opened_as(run: Example, index: int) -> Opened:
    """The conversation that the example's conversation.start ``index`` gives."""
    media = run.cloud(index)["media"]["livekit"]
    return Opened(media["url"], media["token"])


async def test_the_conversation_example_runs_as_it_says() -> None:
    """The cloud link's example of a conversation: its control channel's part, which opens it,
    carries a call of the cloud's during it, and keeps the device's end. The room's part is
    the agent's."""
    run = Example("conversation.json")
    store, conversations = Store(), Conversations()
    conversations.answer = opened_as(run, 3)
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, opening))  # type: ignore[arg-type]
    channel.say(run.device(0))
    run.check(await channel.hear(), 1)
    channel.say(run.device(2))
    run.check(await channel.hear(), 3)
    conversation = UUID(run.device(2)["conversation"])
    assert conversations.requested == [
        Requested(
            conversation,
            opening.device_id,
            HOME,
            opening.registered,
            "wake_word",
            82.0,
            False,
            "Asia/Ho_Chi_Minh",
            ("vi", "en"),
        )
    ]
    session = session_of(replica, channel)
    assert session.conversation == conversation
    # A call of the cloud's own, as its MCP client would send it.
    session._send(run.cloud(11))
    run.check(await channel.hear(), 11)
    channel.say(run.device(12))
    channel.say(run.device(24))
    await until(lambda: conversations.kept == [(opening.device_id, conversation, "idle")])
    assert session.conversation is None
    channel.gone()
    await serving
    assert channel.sent.empty()


@pytest.mark.parametrize(
    ("name", "call", "end"),
    [
        pytest.param("turns.json", 11, 21, id="turns.json"),
        pytest.param("room-closed.json", None, 9, id="room-closed.json"),
    ],
)
async def test_the_examples_of_turns_run_as_they_say(name: str, call: int | None, end: int) -> None:
    """The cloud link's examples of how turns close, and of a room that closes before the
    conversation's end came: their control channel's part, whose conversation the agent ends. The
    room's part is the agent's (tests/conversation/test_agent.py)."""
    run = Example(name)
    store, conversations = Store(), Conversations()
    conversations.answer = opened_as(run, 3)
    replica = links(store, conversations=conversations)
    channel = Channel()
    serving = asyncio.create_task(replica.serve(channel, held(store)))  # type: ignore[arg-type]
    channel.say(run.device(0))
    run.check(await channel.hear(), 1)
    channel.say(run.device(2))
    run.check(await channel.hear(), 3)
    session = session_of(replica, channel)
    if call is not None:
        session._send(run.cloud(call))
        run.check(await channel.hear(), call)
        channel.say(run.device(call + 1))
    session.end_conversation(UUID(run.device(2)["conversation"]), run.cloud(end)["reason"])
    run.check(await channel.hear(), end)
    assert session.conversation is None
    channel.gone()
    await serving
    assert channel.sent.empty()


async def test_the_resume_in_conversation_example_runs_as_it_says() -> None:
    """The cloud link's example of a session that loses its connection in a conversation, and
    that a newer connection resumes while the older holds it: the hello names the
    conversation, which the session holds again (The session, hello: The conversation)."""
    run = Example("resume-in-conversation.json")
    store, bus, conversations = Store(), Bus(), Conversations()
    conversations.answer = opened_as(run, 3)
    replica = links(store, hints=bus, conversations=conversations)
    opening = held(store)
    first, second = Channel(), Channel()
    async with running(replica, heard=bus):
        older = asyncio.create_task(replica.serve(first, opening))  # type: ignore[arg-type]
        first.say(run.device(0))
        run.check(await first.hear(), 1)
        first.say(run.device(2))
        run.check(await first.hear(), 3)
        conversation = UUID(run.device(2)["conversation"])
        first.say(run.device(6))
        run.check(await first.hear(), 7)
        session = session_of(replica, first)
        session._send(run.cloud(13))
        run.check(await first.hear(), 13)
        first.say(run.device(14))
        await until(lambda: session.received == 2)
        session._send(run.cloud(20))
        run.check(await first.hear(), 20)
        # The device's answer, 21, its ping, 27, and the cloud's call, 24, are lost on the way.
        session._send(run.cloud(24))
        newer = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
        second.say(run.device(34))
        run.check(await second.hear(), 35)
        await older
        assert first.closed == 4000
        assert session_of(replica, second).conversation == conversation
        run.check(await second.hear(), 36)
        for index in (37, 38, 40):
            second.say(run.device(index))
        await until(lambda: conversations.kept == [(opening.device_id, conversation, "idle")])
        second.say(run.device(42))
        run.check(await second.hear(), 43)
        second.gone()
        await newer
    assert second.sent.empty()


async def test_the_resume_after_idle_example_runs_as_it_says() -> None:
    """The cloud link's example of a session resumed after its device ended its conversation
    while its control channel carried nothing: the hello leaves the conversation out, and
    the cloud ends it with error, sending nothing for it (The session, hello: The
    conversation)."""
    run = Example("resume-after-idle.json")
    store, records, conversations = Store(), Records(), Conversations()
    conversations.answer = opened_as(run, 5)
    replica = links(store, records=records, conversations=conversations)
    opening = held(store)
    first, second = Channel(), Channel()
    serving = asyncio.create_task(replica.serve(first, opening))  # type: ignore[arg-type]
    first.say(run.device(0))
    run.check(await first.hear(), 1)
    first.say(run.device(2))
    run.check(await first.hear(), 3)
    first.say(run.device(4))
    run.check(await first.hear(), 5)
    conversation = UUID(run.device(4)["conversation"])
    # The device's ping, 18, is lost on the way; the cloud gives the connection up.
    first.gone()
    await serving
    assert conversations.kept == []
    serving = asyncio.create_task(replica.serve(second, opening))  # type: ignore[arg-type]
    second.say(run.device(22))
    run.check(await second.hear(), 23)
    assert conversations.kept == [(opening.device_id, conversation, "error")]
    assert session_of(replica, second).conversation is None
    second.say(run.device(24))
    run.check(await second.hear(), 25)
    second.gone()
    await serving
    assert second.sent.empty()


@pytest.mark.parametrize(
    ("context", "battery", "charging"),
    [({"battery": 82, "charging": True}, 82.0, True), ({}, None, None)],
    ids=["told", "untold"],
)
async def test_a_request_asks_for_what_its_device_and_its_hello_say(
    context: dict[str, Any], battery: float | None, charging: bool | None
) -> None:
    """The device's snapshot, its battery a number of either kind, and what its hello says of
    its place and its languages (IO-4)."""
    store, conversations = Store(), Conversations()
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    first = hello(time_zone="Europe/Paris", languages=["fr", "en"])
    serving, _ = await opened(replica, opening, channel, first)
    conversation = uuid.uuid7()
    channel.say(request(conversation, trigger="touch", context=context))
    answer = await channel.hear()
    assert (answer["type"], answer["code"]) == ("error", "unavailable")
    [requested] = conversations.requested
    assert requested == Requested(
        conversation,
        opening.device_id,
        HOME,
        opening.registered,
        "touch",
        battery,
        charging,
        "Europe/Paris",
        ("fr", "en"),
    )
    assert repr(requested.battery) == repr(battery)
    channel.gone()
    await serving


@pytest.mark.parametrize(
    ("refused", "told"),
    [
        (Refused(Code.LIMIT_REACHED, 3600), {"code": "limit_reached", "retry_after": 3600}),
        (Refused(Code.UNAVAILABLE), {"code": "unavailable"}),
    ],
    ids=["limit_reached", "unavailable"],
)
async def test_a_refused_request_is_told_why_and_when_to_ask_again(
    refused: Refused, told: dict[str, Any]
) -> None:
    store, conversations = Store(), Conversations()
    conversations.answer = refused
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    channel.say(request(uuid.uuid7()))
    answer = await channel.hear()
    assert answer.pop("message")
    assert answer == {"type": "error", "seq": 1, "reply_to": 1} | told
    assert session_of(replica, channel).conversation is None
    channel.gone()
    await serving


async def test_a_request_that_fails_is_told_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    store, conversations = Store(), Conversations()
    conversations.answer = ConnectionError("the database is gone")
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    channel.say(request(uuid.uuid7()))
    answer = await channel.hear()
    assert (answer["type"], answer["code"]) == ("error", "unavailable")
    assert "retry_after" not in answer
    assert "a conversation could not be opened" in [r.getMessage() for r in caplog.records]
    assert session_of(replica, channel).conversation is None
    channel.gone()
    await serving


@pytest.mark.parametrize(
    "first",
    [hello(conversations=False), hello(media=["another"])],
    ids=["no conversations", "no livekit"],
)
async def test_a_session_without_conversations_asks_for_none(first: dict[str, Any]) -> None:
    """The cloud holds conversations with a device whose hello holds them, through LiveKit
    (The session, hello)."""
    store, conversations = Store(), Conversations()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving, said = await opened(replica, opening, channel, first)
    assert said["conversations"] is False
    channel.say(request(uuid.uuid7()))
    answer = await channel.hear()
    assert (answer["type"], answer["code"]) == ("error", "unavailable")
    assert conversations.requested == []
    channel.gone()
    await serving


async def test_a_resumed_hello_says_the_conversations_that_its_session_began_with() -> None:
    """The cloud's conversations is a term of the session, which its resumed hello says again
    (The session, hello: A resuming hello): a session whose cloud said that it held none, as
    the cloud of before did in a session of 3.14, holds none once resumed, though the device's
    hello holds them; the device's next session does."""
    store, records, conversations = Store(), Records(), Conversations()
    conversations.answer = OPENED
    replica = links(store, records=records, conversations=conversations)
    opening = held(store)
    session = (await answered_hello(replica, opening, hello()))["session"]
    parked = records.held[opening.device_id]
    parked.record = dataclasses.replace(parked.record, conversations=False)
    channel = Channel()
    serving, said = await opened(replica, opening, channel, resuming(session, 0))
    assert (said["session"], said["conversations"]) == (session, False)
    channel.say(request(uuid.uuid7()))
    answer = await channel.hear()
    assert (answer["type"], answer["code"]) == ("error", "unavailable")
    assert conversations.requested == []
    channel.gone()
    await serving
    channel = Channel()
    serving, said = await opened(replica, opening, channel, hello())
    assert said["session"] != session and said["conversations"] is True
    channel.gone()
    await serving


@pytest.mark.parametrize("joined", [True, False], ids=["joined", "a drop in not taken yet"])
async def test_a_request_in_a_conversation_leaves_it(joined: bool) -> None:
    """The device asks for a conversation while the session holds another: the device left
    it, which the cloud ends with error once the device has it; a Drop In that the device
    has not taken yet, the module that opened it ends as its device refuses it
    (Conversations, Opening one)."""
    store, conversations = Store(), Conversations()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    session = session_of(replica, channel)
    left, asked = uuid.uuid7(), uuid.uuid7()
    if joined:
        channel.say(request(left))
        assert (await channel.hear())["type"] == "conversation.start"
    else:
        conversations.holds[opening.device_id] = HeldConversation(left, False, drop_in=True)
        session.hold(left, 7, drop_in=True)
    channel.say(request(asked, seq=2 if joined else 1))
    start = await channel.hear()
    assert (start["type"], start["conversation"]) == ("conversation.start", str(asked))
    assert conversations.kept == ([(opening.device_id, left, "error")] if joined else [])
    assert (session.conversation, session.drop_in) == (asked, False)
    channel.gone()
    await serving


async def test_a_refused_request_in_a_conversation_leaves_the_session_holding_none() -> None:
    """The device left its conversation as it asked for another, which the cloud refused: the
    session holds neither, so that its next check ends nothing, and a Drop In finds the device
    free (the review of #89, M8)."""
    store, conversations = Store(), Conversations()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    takes = {"protocol": f"3.{MINOR}", "device": ROBOT, "drop_in": {"on": True}}
    serving, _ = await opened(replica, opening, channel, hello(**takes))
    session = session_of(replica, channel)
    left = uuid.uuid7()
    channel.say(request(left))
    assert (await channel.hear())["type"] == "conversation.start"
    conversations.answer = Refused(Code.UNAVAILABLE)
    channel.say(request(uuid.uuid7(), seq=2))
    answer = await channel.hear()
    assert (answer["type"], answer["code"]) == ("error", "unavailable")
    assert conversations.kept == [(opening.device_id, left, "error")]
    assert session.conversation is None
    await replica._check(replica._held())
    assert channel.sent.empty()
    dropping = uuid.uuid7()
    conversations.holds[opening.device_id] = HeldConversation(dropping, True, drop_in=True)
    assert session.ask(drop_in_start(session, dropping)) is None
    start = await channel.hear()
    assert (start["type"], start["conversation"]) == ("conversation.start", str(dropping))
    channel.gone()
    await serving


class Reading(Conversations):
    """Conversations whose ``held``, once ``slow``, waits until ``read`` is set, having set
    ``reading``: a check that reads them while the session goes on."""

    def __init__(self) -> None:
        super().__init__()
        self.slow = False
        self.reading = asyncio.Event()
        self.read = asyncio.Event()

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        if self.slow:
            self.reading.set()
            await self.read.wait()
        return await super().held(conversations)


@pytest.mark.parametrize("removed", [False, True], ids=["in its home", "removed"])
async def test_a_conversation_opened_as_a_check_reads_is_held_unless_its_device_left(
    removed: bool,
) -> None:
    """The device asks for one while a check reads what the sessions hold (the review of #89):
    the check leaves it to the next, which reads it, rather than ending it lost; but once the
    check found the device gone from its home, the session holds it not, and the device hears
    unavailable, then its bye, with no token to the room. The conversation then ends error."""
    store, conversations = Store(), Reading()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    session = session_of(replica, channel)
    left, asked = uuid.uuid7(), uuid.uuid7()
    channel.say(request(left))
    assert (await channel.hear())["type"] == "conversation.start"
    if removed:
        del store.held[opening.device_id]
    conversations.slow = True
    checking = asyncio.create_task(replica._check(replica._held()))
    await conversations.reading.wait()
    channel.say(request(asked, seq=2))
    answer = await channel.hear()
    conversations.read.set()
    await checking
    if removed:
        assert (answer["type"], answer["code"]) == ("error", "unavailable")
        assert await channel.hear() == {"type": "bye", "reason": "revoked"}
        await serving
        assert conversations.kept == [
            (opening.device_id, left, "error"),
            (opening.device_id, asked, "error"),
        ]
        return
    assert (answer["type"], answer["conversation"]) == ("conversation.start", str(asked))
    assert channel.sent.empty()
    assert session.conversation == asked
    assert conversations.kept == [(opening.device_id, left, "error")]
    channel.gone()
    await serving


def drop_in_start(session: Any, conversation: UUID) -> Relayed:
    """A Drop In's conversation.start to ``session``'s device, as the drop_ins module relays
    it."""
    start = ConversationStart(conversation, OPENED.url, OPENED.token, "member-1", "Linh")
    request = DeviceRequest(CONVERSATION_START, start=start)
    return Relayed(uuid.uuid7(), session.device_id, session.connection, request, uuid.uuid7())


@pytest.mark.parametrize(
    ("how", "reason"),
    [
        pytest.param("asked", "error", id="asked"),
        pytest.param("relayed", "not_allowed", id="a drop in relayed"),
        pytest.param("named", "not_allowed", id="a drop in that its hello names"),
        pytest.param("again", "not_allowed", id="a drop in sent again to a resume"),
    ],
)
async def test_the_conversation_of_a_device_that_left_its_home_ends_before_its_bye(
    how: str, reason: str
) -> None:
    """A Drop In ends not_allowed as its device leaves its home, another error: the cloud
    link names no other reason for it (Drop In, Ending; Ending). The session knows a Drop In
    however it holds it: relayed, named by the device's hello, or sent again to a resume."""
    store, conversations = Store(), Conversations()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    conversation = uuid.uuid7()
    drop_in = HeldConversation(conversation, True, drop_in=True)
    if how == "named":
        conversations.holds[opening.device_id] = drop_in
    # A robot that takes Drop Ins, as a session must for a Drop In's start (Drop In).
    takes = {"protocol": f"3.{MINOR}", "device": ROBOT, "drop_in": {"on": True}}
    named = {"conversation": str(conversation)} if how == "named" else {}
    channel = Channel()
    serving, answer = await opened(replica, opening, channel, hello(**takes, **named))
    if how == "asked":
        channel.say(request(conversation))
        assert (await channel.hear())["type"] == "conversation.start"
    elif how != "named":
        # Kept before it is relayed, as the drop_ins module keeps it.
        conversations.holds[opening.device_id] = drop_in
        session = session_of(replica, channel)
        assert session.ask(drop_in_start(session, conversation)) is None
        assert (await channel.hear())["type"] == "conversation.start"
    if how == "again":
        channel.gone()
        await serving
        channel = Channel()
        again = resuming(answer["session"], 0, **takes)
        serving, resumed = await opened(replica, opening, channel, again)
        assert resumed["resumed"] is True
        assert (await channel.hear())["type"] == "conversation.start"
    del store.held[opening.device_id]
    await replica._check(replica._held())
    end = await channel.hear()
    assert (end["type"], end["conversation"], end["reason"]) == (
        "conversation.end",
        str(conversation),
        reason,
    )
    assert await channel.hear() == {"type": "bye", "reason": "revoked"}
    await serving
    assert conversations.kept == [(opening.device_id, conversation, reason)]


async def test_a_removed_device_s_conversation_that_the_cloud_forgot_ends_error() -> None:
    """Not lost: the cloud forgets what it keeps of a device that left its home, its
    conversations included, maybe before its session's check (the cloud link, leave)."""
    store, conversations = Store(), Conversations()
    conversations.answer = OPENED
    replica = links(store, conversations=conversations)
    opening = held(store)
    channel = Channel()
    serving = await started(replica, opening, channel)
    conversation = uuid.uuid7()
    channel.say(request(conversation))
    assert (await channel.hear())["type"] == "conversation.start"
    del store.held[opening.device_id]
    del conversations.holds[opening.device_id]
    await replica._check(replica._held())
    end = await channel.hear()
    assert (end["type"], end["conversation"], end["reason"]) == (
        "conversation.end",
        str(conversation),
        "error",
    )
    assert await channel.hear() == {"type": "bye", "reason": "revoked"}
    await serving


# What a device offers (Capabilities: MCP; docs/decisions/0035-the-assistant-acts-on-its-device.md).
CHANGED = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}


def mcp(seq: int, payload: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """The device's MCP message ``seq``."""
    return {"type": "mcp", "seq": seq, "payload": payload, **changes}


def listed(seq: int, asked: dict[str, Any], *names: str) -> dict[str, Any]:
    """The device's message ``seq``: the catalogue that the cloud ``asked`` for, which offers
    ``names``."""
    definitions = [
        {
            "name": name,
            "description": "What it does",
            "inputSchema": {"type": "object"},
            "_meta": {"ai-platform/safety": "informational"},
        }
        for name in names
    ]
    result = {"jsonrpc": "2.0", "id": asked["payload"]["id"], "result": {"tools": definitions}}
    return mcp(seq, result, reply_to=asked["seq"])


def offered(store: Store) -> list[list[str]]:
    """The names that each catalogue kept offers."""
    return [[definition["name"] for definition in each] for each in store.catalogues]


async def asked_catalogue(channel: Channel) -> dict[str, Any]:
    """The cloud's next message, which asks for the catalogue."""
    asked = await channel.hear()
    assert asked["payload"]["method"] == "tools/list", asked
    return asked


async def followed(channel: Channel) -> dict[str, Any]:
    """The cloud's request for the catalogue, after the one to hear of its changes."""
    assert (await channel.hear())["payload"]["method"] == "subscriptions/listen"
    return await asked_catalogue(channel)


async def test_the_session_example_s_catalogue_is_kept() -> None:
    """The cloud link's example of a session, as far as its catalogue goes: what the cloud asks
    is the example's but for its identifiers, and what the device says is the example's."""
    run = Example("session.json")
    store = Store()
    replica = links(store, capabilities=64)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel, run.device(0))

    def same(said: dict[str, Any], index: int) -> bool:
        example = run.cloud(index)["payload"]
        return said["type"] == "mcp" and said["payload"] | {"id": example["id"]} == example

    listening = await channel.hear()
    assert same(listening, 4)
    asked = await channel.hear()
    assert same(asked, 6)
    acknowledged, catalogue = run.device(5), run.device(7)
    channel.say(acknowledged | {"seq": 1, "reply_to": listening["seq"]})
    channel.say(catalogue | {"seq": 2, "reply_to": asked["seq"]})
    await until(lambda: len(store.catalogues) == 1)
    assert list(store.catalogues[0]) == catalogue["payload"]["result"]["tools"]
    # The device says that its catalogue changed: the cloud reads it again (EXT-4).
    channel.say(run.device(18) | {"seq": 3})
    channel.say(listed(4, await asked_catalogue(channel)))
    await until(lambda: len(store.catalogues) == 2)
    assert store.catalogues[1] == ()  # and it may offer nothing
    channel.gone()
    await serving


async def test_changes_told_while_the_cloud_reads_a_catalogue_are_read_once_after_it() -> None:
    store = Store()
    replica = links(store, capabilities=64)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    asked = await followed(channel)
    channel.say(mcp(1, CHANGED))
    channel.say(mcp(2, CHANGED))
    await handled(channel, 2)
    channel.say(listed(3, asked, "before"))
    channel.say(listed(4, await asked_catalogue(channel), "after"))
    await handled(channel, 4)
    assert offered(store) == [["before"], ["after"]]
    channel.gone()
    await serving


async def test_a_catalogue_that_does_not_come_is_asked_again_once_it_changed() -> None:
    """The cloud waits answer_timeout for it, past which its answer is none that it waits for."""
    store = Store()
    replica = links(store, capabilities=64, answer_timeout=0.5)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    first = await followed(channel)
    channel.say(mcp(1, CHANGED))
    second = await asked_catalogue(channel)
    channel.say(listed(2, first, "late"))
    channel.say(listed(3, second, "in_time"))
    await handled(channel, 3)
    assert offered(store) == [["in_time"]]
    # One that did not change is asked no more, until it does.
    await asyncio.sleep(0.6)
    await handled(channel, 3)
    channel.say(mcp(4, CHANGED))
    await asked_catalogue(channel)
    channel.gone()
    await serving


async def test_each_catalogue_is_waited_for_from_when_it_was_asked_for() -> None:
    """The wait for one that came ends nothing of the wait for the next."""
    store = Store()
    replica = links(store, capabilities=64, answer_timeout=1)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    channel.say(listed(1, await followed(channel), "before"))
    await until(lambda: len(store.catalogues) == 1)
    await asyncio.sleep(0.5)
    channel.say(mcp(2, CHANGED))
    asked = await asked_catalogue(channel)
    await asyncio.sleep(0.6)
    channel.say(listed(3, asked, "after"))
    await handled(channel, 3)
    assert offered(store) == [["before"], ["after"]]
    channel.gone()
    await serving


async def test_a_session_that_pauses_as_it_keeps_a_catalogue_asks_for_no_other() -> None:
    """Asked for then, it would wait for the session that resumes, which asks for its own."""
    store = Store()
    replica = links(store, capabilities=64, records=Records())
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    session = session_of(replica, channel)
    asked = await followed(channel)
    keeping, go = asyncio.Event(), asyncio.Event()

    async def slowly() -> None:
        keeping.set()
        await go.wait()

    store.listing = slowly
    channel.say(mcp(1, CHANGED))
    channel.say(listed(2, asked, "one"))
    await until(keeping.is_set)
    channel.gone()
    await until(lambda: session._halted)
    go.set()
    await serving
    assert offered(store) == [["one"]]
    assert session.sent == asked["seq"]


async def test_a_session_that_resumes_reads_the_catalogue_again_with_one_subscription() -> None:
    store, records = Store(), Records()
    replica = links(store, records=records, capabilities=64)
    opening, channel = held(store), Channel()
    serving, answer = await opened(replica, opening, channel)
    listening = await channel.hear()
    asked = await asked_catalogue(channel)
    channel.say(listed(1, asked, "one"))
    await handled(channel, 1)
    channel.gone()
    await serving
    again = Channel()
    serving, resumed = await opened(
        replica, opening, again, resuming(answer["session"], asked["seq"])
    )
    assert resumed["resumed"] is True
    ended = await again.hear()
    assert ended["payload"]["method"] == "notifications/cancelled"
    assert ended["payload"]["params"] == {"requestId": listening["payload"]["id"]}
    assert (await again.hear())["payload"] == listening["payload"]
    once_more = await asked_catalogue(again)
    assert once_more["payload"]["id"] != asked["payload"]["id"]
    again.say(listed(2, once_more, "two"))
    await handled(again, 2)
    assert offered(store) == [["one"], ["two"]]
    again.gone()
    await serving


async def test_what_a_device_offers_stays_when_it_cannot_be_read_or_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store()
    replica = links(store, capabilities=1)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    asked = await followed(channel)
    refusal = {"jsonrpc": "2.0", "id": asked["seq"], "error": {"code": -32603, "message": "no"}}
    channel.say(mcp(1, refusal, reply_to=asked["seq"]))
    channel.say(mcp(2, CHANGED))

    async def failing() -> None:
        raise OSError("the store is gone")

    store.listing = failing
    channel.say(listed(3, await asked_catalogue(channel), "one"))
    await handled(channel, 3)
    assert store.catalogues == []
    # The session goes on, and the next change brings it again, without what is too much.
    store.listing = nothing
    channel.say(mcp(4, CHANGED))
    channel.say(listed(5, await asked_catalogue(channel), "one", "two"))
    await handled(channel, 5)
    assert offered(store) == [["one"]]
    assert [
        (record.getMessage(), getattr(record, "left_out", None))
        for record in caplog.records
        if "offers" in record.getMessage()
    ] == [
        ("a device did not say what it offers", None),
        ("what a device offers could not be kept", None),
        ("the cloud leaves out some of what a device offers", "1"),
    ]
    channel.gone()
    await serving


async def test_a_cloud_that_takes_no_capabilities_asks_for_none() -> None:
    store = Store()
    replica = links(store, capabilities=0)
    channel = Channel()
    serving, _ = await opened(replica, held(store), channel)
    channel.say(mcp(1, CHANGED))
    await handled(channel, 1)
    channel.gone()
    await serving

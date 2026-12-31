# SPDX-License-Identifier: MIT
"""The update channels' files, as the cloud reads them to announce releases to the devices
and to give the app their notes (platform/protocols/updates/README.md; the cloud link 3.9,
Update notices; docs/decisions/0015-update-notices-and-requests.md):
``platform/vectors/choosing.json`` holds the choices that every side makes alike."""

import asyncio
import gzip
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from examples import unaccounted
from pydantic import ValidationError
from releases import example

from ai_cloud.shared.protocols import platform_dir
from ai_cloud.updates.adapters.http import MAX_REDIRECTS, HttpPublisher, client
from ai_cloud.updates.domain.channels import LARGEST_FILE, ChannelFile, announced
from ai_cloud.updates.domain.errors import FileUnreadable
from ai_cloud.updates.ports import Fetched
from ai_cloud.updates.service import ChannelsService
from ai_cloud.updates.settings import UpdatesSettings

pytestmark = pytest.mark.anyio

CHOOSING = json.loads(
    (platform_dir().parent / "vectors" / "choosing.json").read_text(encoding="utf-8")
)["vectors"]
STABLE = "https://updates.test/v1/stable.json"
BETA = "https://updates.test/v1/beta.json"
# The update channels' examples, each the file of a channel, and a test that reads each.
REPLAYED = {
    "stable.json": "updates/test_channels.py::test_each_channel_s_file_offers_its_releases",
    "beta.json": "updates/test_channels.py::test_each_channel_s_file_offers_its_releases",
}


def test_every_channel_example_is_read() -> None:
    assert unaccounted("updates", REPLAYED, {}) == []


def release(version: str, **more: Any) -> dict[str, Any]:
    return {
        "kind": "robot",
        "model": "concept-v0",
        "version": version,
        "url": f"https://updates.test/robot-{version}.raucb",
        "size": 1,
        "sha256": "0" * 64,
        **more,
    }


def channel_file(channel: str, *releases: dict[str, Any]) -> dict[str, Any]:
    return {"channel": channel, "releases": list(releases)}


# Choosing a release.


@pytest.mark.parametrize("vector", CHOOSING, ids=[vector["id"] for vector in CHOOSING])
def test_each_file_offers_what_every_side_chooses(vector: dict[str, Any]) -> None:
    device = vector["device"]
    offered = ChannelFile.read(vector["file"]).offered(
        device["channel"], device["kind"], device["model"], device["software"]
    )
    assert (None if offered is None else offered.version) == vector["offers"]


def test_a_release_is_announced_only_above_what_the_device_reports() -> None:
    file = ChannelFile.read(example("stable"))
    on = ("stable", "robot", "concept-v0", "0.6.3")
    assert announced(file, *on, None) == "0.8.0"
    assert announced(file, *on, "0.7.0") == "0.8.0"
    assert announced(file, *on, "0.8.0") is None
    assert announced(file, *on, "0.9.0") is None
    # A version that SemVer does not read is none.
    assert announced(file, *on, "0.8") == "0.8.0"
    assert announced(file, "beta", "robot", "concept-v0", "0.6.3", None) is None
    assert announced(file, "stable", "robot", "concept-v0", "0.8.0", None) is None


def test_the_notes_are_those_of_the_first_release_of_that_precedence() -> None:
    file = ChannelFile.read(
        channel_file(
            "stable",
            release("0.8.0+a", notes="https://notes.test/a"),
            release("0.8.0+b", notes="https://notes.test/b"),
            release("0.9.0"),
            release("0.8.0", model="concept-v1", notes="https://notes.test/v1"),
        )
    )
    first = file.release("robot", "concept-v0", "0.8.0")
    assert first is not None
    assert first.notes == "https://notes.test/a"
    assert file.release("robot", "concept-v0", "0.8.0+c") == first
    found = file.release("robot", "concept-v0", "0.9.0")
    assert found is not None
    assert found.notes is None
    assert file.release("robot", "concept-v0", "0.7.0") is None
    assert file.release("robot", "concept-v0", "zero") is None
    other = file.release("robot", "concept-v1", "0.8.0")
    assert other is not None
    assert other.notes == "https://notes.test/v1"


# Reading the files.


class Publisher:
    """Files at their addresses, as a publisher serves them: ``read`` raises
    ``FileUnreadable`` for an address in ``failing``, and answers None for an unchanged file,
    whose etag it got. ``asked`` has each read's address and etag."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[bytes, str | None]] = {}
        self.failing: set[str] = set()
        self.asked: list[tuple[str, str | None]] = []

    def serve(self, address: str, file: Any, etag: str | None = None) -> None:
        body = file if isinstance(file, bytes) else json.dumps(file).encode()
        self.files[address] = (body, etag)

    async def read(self, address: str, etag: str | None) -> Fetched | None:
        self.asked.append((address, etag))
        if address in self.failing:
            raise FileUnreadable("the read failed: ConnectError")
        body, now = self.files[address]
        if etag is not None and etag == now:
            return None
        return Fetched(body, now)


def channels(publisher: Publisher, **addresses: str) -> ChannelsService:
    return ChannelsService(publisher, addresses=addresses, check=600)


async def test_each_channel_s_file_offers_its_releases() -> None:
    publisher = Publisher()
    publisher.serve(STABLE, example("stable"))
    publisher.serve(BETA, example("beta"))
    service = channels(publisher, stable=STABLE, beta=BETA)
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) is None
    await service.refresh()
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) == "0.8.0"
    assert service.announced("beta", "robot", "concept-v0", "0.8.0", None) == "0.9.0-beta.2"
    assert service.announced("nightly", "robot", "concept-v0", "0.8.0", None) is None
    assert (
        service.notes("stable", "robot", "concept-v0", "0.8.0")
        == "https://github.com/trungnguyen278/ai-robot/releases/tag/v0.8.0"
    )
    assert service.notes("stable", "robot", "concept-v0", "0.7.0") is None
    assert service.notes("nightly", "robot", "concept-v0", "0.8.0") is None


async def test_a_file_unchanged_since_is_asked_for_by_its_etag() -> None:
    publisher = Publisher()
    publisher.serve(STABLE, example("stable"), '"1"')
    service = channels(publisher, stable=STABLE)
    await service.refresh()
    await service.refresh()
    assert publisher.asked == [(STABLE, None), (STABLE, '"1"')]
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) == "0.8.0"
    # A file served without an etag is asked for whole again.
    publisher.serve(STABLE, channel_file("stable", release("0.9.0")))
    await service.refresh()
    await service.refresh()
    assert publisher.asked[2:] == [(STABLE, '"1"'), (STABLE, None)]
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) == "0.9.0"


@pytest.mark.parametrize(
    "served",
    [
        b"{not json",
        b'{"channel": "stable", "releases": [], "x": "\\ud800"}',
        {"channel": "stable"},
        channel_file("beta", release("0.9.0")),
        channel_file("stable", release("0.9")),
    ],
    ids=["not-json", "lone-surrogate", "schema", "other-channel", "not-semver"],
)
async def test_a_file_that_the_cloud_does_not_take_changes_nothing(
    served: Any, caplog: pytest.LogCaptureFixture
) -> None:
    publisher = Publisher()
    publisher.serve(STABLE, example("stable"), '"1"')
    service = channels(publisher, stable=STABLE)
    await service.refresh()
    publisher.serve(STABLE, served, '"2"')
    with caplog.at_level(logging.INFO, "ai_cloud.updates"):
        await service.refresh()
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) == "0.8.0"
    [record] = [
        each
        for each in caplog.records
        if each.name.startswith("ai_cloud.updates") and each.levelno == logging.WARNING
    ]
    assert record.channel == "stable"  # type: ignore[attr-defined]
    # Its etag is not the one held: the file is read whole next time.
    await service.refresh()
    assert publisher.asked[-1] == (STABLE, '"1"')


CANNOT = "a channel's file cannot be read: the cloud keeps what it knew"


async def test_a_channel_s_failures_are_logged_once_each_until_it_can_be_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    publisher = Publisher()
    publisher.serve(STABLE, example("stable"))
    publisher.serve(BETA, example("beta"))
    publisher.failing.add(STABLE)
    service = channels(publisher, stable=STABLE, beta=BETA)
    with caplog.at_level(logging.INFO, "ai_cloud.updates"):
        await service.refresh()
        await service.refresh()
        # Another failure: the publisher answers with another channel's file.
        publisher.failing.clear()
        publisher.serve(STABLE, example("beta"))
        await service.refresh()
        await service.refresh()
        # The first again, which is no news while the channel cannot be read.
        publisher.failing.add(STABLE)
        await service.refresh()
        publisher.failing.clear()
        publisher.serve(STABLE, example("stable"))
        await service.refresh()
        await service.refresh()
        # And is, once it could be.
        publisher.failing.add(STABLE)
        await service.refresh()
    said = [
        (
            record.levelname,
            record.getMessage(),
            getattr(record, "channel", None),
            getattr(record, "reason", None),
        )
        for record in caplog.records
        if record.name.startswith("ai_cloud.updates")
    ]
    assert said == [
        ("WARNING", CANNOT, "stable", "the read failed: ConnectError"),
        ("INFO", "a channel's file was read", "beta", None),
        ("WARNING", CANNOT, "stable", "the file is of another channel"),
        ("INFO", "a channel's file was read", "stable", None),
        ("INFO", "a channel's file can be read again", "stable", None),
        ("WARNING", CANNOT, "stable", "the read failed: ConnectError"),
    ]
    # The other channel's file was read all along.
    assert service.announced("beta", "robot", "concept-v0", "0.8.0", None) == "0.9.0-beta.2"
    # No address in the logs: a deployment's own.
    assert all(STABLE not in record.getMessage() for record in caplog.records)


async def test_the_files_are_read_at_once_then_every_check_until_stopped() -> None:
    publisher = Publisher()
    publisher.serve(STABLE, example("stable"))
    service = ChannelsService(publisher, addresses={"stable": STABLE}, check=0.05)
    stop = asyncio.Event()
    running = asyncio.create_task(service.run(stop))
    async with asyncio.timeout(5):
        while len(publisher.asked) < 3:
            await asyncio.sleep(0.01)
    stop.set()
    async with asyncio.timeout(5):
        await running


async def test_a_failure_that_no_check_foresaw_stops_no_other_channel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(Publisher):
        """Fails, at the addresses in ``broken``, as no check foresaw."""

        def __init__(self) -> None:
            super().__init__()
            self.broken: set[str] = set()

        async def read(self, address: str, etag: str | None) -> Fetched | None:
            if address not in self.broken:
                return await super().read(address, etag)
            self.asked.append((address, etag))
            raise RuntimeError("a bug")

    publisher = Broken()
    publisher.serve(STABLE, example("stable"), '"1"')
    publisher.serve(BETA, example("beta"), '"2"')
    service = channels(publisher, stable=STABLE, beta=BETA)
    await service.refresh()
    publisher.broken.add(STABLE)
    caplog.clear()
    with caplog.at_level(logging.INFO, "ai_cloud.updates"):
        await service.refresh()
        await service.refresh()
        publisher.broken.clear()
        await service.refresh()
    # The other channel is read all along, and the one that failed without its tag, in case
    # the tag was the cause.
    assert publisher.asked[2:] == [
        (STABLE, '"1"'),
        (BETA, '"2"'),
        (STABLE, None),
        (BETA, '"2"'),
        (STABLE, None),
        (BETA, '"2"'),
    ]
    failed, recovered = [each for each in caplog.records if each.name.startswith("ai_cloud")]
    assert (failed.levelname, failed.getMessage()) == (
        "WARNING",
        "a channel's file cannot be read: the cloud keeps what it knew",
    )
    # With the failure itself, which no reason names.
    assert failed.exc_info
    assert failed.exc_info[0] is RuntimeError
    assert recovered.getMessage() == "a channel's file can be read again"
    assert service.announced("stable", "robot", "concept-v0", "0.6.3", None) == "0.8.0"


async def test_failures_that_no_check_foresaw_are_told_apart_by_their_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Raising(Publisher):
        """Raises ``raising`` at the addresses in ``failing``, as no check foresaw."""

        raising: type[Exception] = RuntimeError

        async def read(self, address: str, etag: str | None) -> Fetched | None:
            if address not in self.failing:
                return await super().read(address, etag)
            raise self.raising("a bug")

    publisher = Raising()
    publisher.serve(STABLE, example("stable"))
    publisher.failing.add(STABLE)
    service = channels(publisher, stable=STABLE)
    with caplog.at_level(logging.INFO, "ai_cloud.updates"):
        for raising in (RuntimeError, RuntimeError, LookupError, LookupError, RuntimeError):
            publisher.raising = raising
            await service.refresh()
    logged = [
        (record.reason, record.exc_info and record.exc_info[0])  # type: ignore[attr-defined]
        for record in caplog.records
        if record.name.startswith("ai_cloud.updates")
    ]
    assert logged == [
        ("an unexpected failure: RuntimeError", RuntimeError),
        ("an unexpected failure: LookupError", LookupError),
    ]


# The configuration.


def settings(**channels: str) -> UpdatesSettings:
    return UpdatesSettings(channel_check=600, channel_timeout=10, channels=channels)


def test_a_channel_is_named_and_placed_as_the_protocol_allows() -> None:
    assert settings(stable=STABLE, beta_2=BETA).channels == {"stable": STABLE, "beta_2": BETA}
    for name in ("Stable", "2beta", "be-ta", "a" * 65):
        with pytest.raises(ValidationError, match="a channel's name") as raised:
            settings(**{name: STABLE})
        assert name not in str(raised.value).split("input_value")[0]
    for where in ("http://updates.test/stable.json", "https://updates.test/a b", "https://"):
        with pytest.raises(ValidationError, match="a channel's address") as raised:
            settings(stable=where)
        assert where not in str(raised.value).split("input_value")[0]


# Reading over HTTPS.


Handler = Callable[[httpx2.Request], httpx2.Response]


def publisher(handler: Handler, timeout: float = 5, **client: Any) -> HttpPublisher:
    return HttpPublisher(
        httpx2.AsyncClient(transport=httpx2.MockTransport(handler), **client), timeout
    )


async def test_a_file_is_read_as_it_is_without_what_the_client_would_add() -> None:
    asked: list[httpx2.Request] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(200, content=b"{}", headers={"ETag": '"7"'})

    reader = publisher(serve, cookies={"session": "kept"}, headers={"X-Identifier": "the cloud's"})
    assert await reader.read(STABLE, None) == Fetched(b"{}", '"7"')
    assert await reader.read(STABLE, '"7"') == Fetched(b"{}", '"7"')
    first, second = asked
    assert first.method == "GET"
    assert str(first.url) == STABLE
    for request in asked:
        assert request.headers["Accept"] == "application/json"
        assert request.headers["Accept-Encoding"] == "identity"
        assert "Cookie" not in request.headers
        assert "X-Identifier" not in request.headers
        assert "Authorization" not in request.headers
    assert "If-None-Match" not in first.headers
    assert second.headers["If-None-Match"] == '"7"'


async def test_an_unchanged_file_is_none_once_asked_for_by_its_etag() -> None:
    reader = publisher(lambda _: httpx2.Response(304))
    assert await reader.read(STABLE, '"7"') is None
    with pytest.raises(FileUnreadable, match="answered 304"):
        await reader.read(STABLE, None)


async def test_redirects_are_followed_to_https_only() -> None:
    def serve(request: httpx2.Request) -> httpx2.Response:
        hops = int(request.url.params.get("hop", "0"))
        if request.url.path == "/plain":
            return httpx2.Response(302, headers={"Location": "http://updates.test/v1/x.json"})
        if hops < int(request.url.params.get("hops", "0")):
            status = (301, 302, 303, 307, 308)[hops % 5]
            hops_to = request.url.params["hops"]
            return httpx2.Response(status, headers={"Location": f"?hops={hops_to}&hop={hops + 1}"})
        return httpx2.Response(200, content=str(hops).encode())

    reader = publisher(serve)
    fetched = await reader.read(f"{STABLE}?hops={MAX_REDIRECTS}", None)
    assert fetched == Fetched(str(MAX_REDIRECTS).encode(), None)
    with pytest.raises(FileUnreadable, match="redirected too many times"):
        await reader.read(f"{STABLE}?hops={MAX_REDIRECTS + 1}", None)
    with pytest.raises(FileUnreadable, match="not https"):
        await reader.read("https://updates.test/plain", None)
    with pytest.raises(FileUnreadable, match="not https"):
        await reader.read("http://updates.test/v1/stable.json", None)


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(404),
        httpx2.Response(500),
        httpx2.Response(204),
        # A redirect without its Location is no redirect.
        httpx2.Response(302),
    ],
    ids=["404", "500", "204", "no-location"],
)
async def test_a_publisher_s_other_answers_are_unreadable(answer: httpx2.Response) -> None:
    with pytest.raises(FileUnreadable):
        await publisher(lambda _: answer).read(STABLE, None)


async def test_a_file_in_a_content_coding_is_unreadable() -> None:
    # Coded as it says, so that only the cloud's refusal, not a failed decoding, refuses it.
    coded = gzip.compress(b"{}")
    answer = httpx2.Response(
        200, stream=httpx2.ByteStream(coded), headers={"Content-Encoding": "gzip"}
    )
    with pytest.raises(FileUnreadable, match="content coding"):
        await publisher(lambda _: answer).read(STABLE, None)


async def test_a_file_is_read_up_to_the_largest_that_the_protocol_allows() -> None:
    def serve(request: httpx2.Request) -> httpx2.Response:
        size = int(request.url.params["size"])
        chunks = [b"x" * (size // 4)] * 4 + [b"x" * (size % 4)]
        return httpx2.Response(200, stream=httpx2.ByteStream(b"".join(chunks)))

    reader = publisher(serve)
    fetched = await reader.read(f"{STABLE}?size={LARGEST_FILE}", None)
    assert fetched is not None
    assert len(fetched.body) == LARGEST_FILE
    with pytest.raises(FileUnreadable, match="larger"):
        await reader.read(f"{STABLE}?size={LARGEST_FILE + 1}", None)
    assert await reader.read(STABLE + "?size=0", None) == Fetched(b"", None)


async def test_a_large_body_is_refused_as_it_arrives() -> None:
    sent = 0
    chunk = b"x" * 65536

    class Large(httpx2.AsyncByteStream):
        # Four times the largest file, in chunks: a read that took the whole body before it
        # counted would pull all of it. Finite, so that such a read fails instead of hanging.
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal sent
            while sent < 4 * LARGEST_FILE:
                sent += len(chunk)
                yield chunk

    with pytest.raises(FileUnreadable, match="larger"):
        await publisher(lambda _: httpx2.Response(200, stream=Large())).read(STABLE, None)
    # Refused once more than the largest arrived: one chunk past it at most.
    assert sent <= LARGEST_FILE + len(chunk)


# The last answer of a read, after a redirect: whether the read takes it, and how.
ENDS = [
    (200, {}, Fetched(b"{}", None)),
    (304, {}, None),
    (404, {}, FileUnreadable),
    (200, {"Content-Encoding": "gzip"}, FileUnreadable),
]


@pytest.mark.parametrize(("status", "headers", "read"), ENDS, ids=["200", "304", "404", "coded"])
async def test_each_answer_is_closed_whether_or_not_its_body_was_read(
    status: int, headers: dict[str, str], read: Any
) -> None:
    # An answer left open keeps its connection from the client's pool.
    closed: list[int] = []

    class Tracked(httpx2.AsyncByteStream):
        def __init__(self, status: int) -> None:
            self.status = status

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{}"

        async def aclose(self) -> None:
            closed.append(self.status)

    def serve(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/v1/stable.json":
            moved = {"Location": "/v1/moved.json"}
            return httpx2.Response(302, headers=moved, stream=Tracked(302))
        return httpx2.Response(status, headers=headers, stream=Tracked(status))

    reader = publisher(serve)
    if read is FileUnreadable:
        with pytest.raises(FileUnreadable):
            await reader.read(STABLE, '"7"')
    else:
        assert await reader.read(STABLE, '"7"') == read
    assert sorted(closed) == sorted([302, status])


@pytest.mark.parametrize(
    ("etag", "kept"),
    [
        (b'"7"', '"7"'),
        (b'W/"a-1"', 'W/"a-1"'),
        (b'""', '""'),
        # RFC 9110 allows obs-text in a tag (8.8.3), which httpx2 takes from an answer and
        # cannot send in a request: "cafe" with an acute e, in UTF-8.
        (b'"caf' + bytes([0xC3, 0xA9]) + b'"', None),
        (b"7", None),
        (b'"7', None),
        (b'"7"x', None),
        (b'"a"b"', None),
    ],
    ids=["strong", "weak", "empty", "obs-text", "unquoted", "unclosed", "trailing", "inner"],
)
async def test_a_tag_is_kept_only_if_the_cloud_can_send_it_back(
    etag: bytes, kept: str | None
) -> None:
    asked: list[httpx2.Request] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        return httpx2.Response(200, content=b"{}", headers=[(b"ETag", etag)])

    reader = publisher(serve)
    fetched = await reader.read(STABLE, None)
    assert fetched == Fetched(b"{}", kept)
    await reader.read(STABLE, kept)
    assert asked[-1].headers.get("If-None-Match") == kept


async def test_the_reads_client_keeps_no_cookie() -> None:
    def serve(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"{}", headers={"Set-Cookie": "session=kept"})

    reads = client(httpx2.MockTransport(serve))
    async with reads:
        await HttpPublisher(reads, 5).read(STABLE, None)
        assert not reads.cookies
        default = httpx2.AsyncClient(transport=httpx2.MockTransport(serve))
        async with default:
            await HttpPublisher(default, 5).read(STABLE, None)
            # A client's own jar would have kept it.
            assert default.cookies


async def test_a_read_that_fails_or_takes_too_long_is_unreadable() -> None:
    def failing(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(FileUnreadable, match="ConnectError"):
        await publisher(failing).read(STABLE, None)

    class Slow(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await asyncio.sleep(5)
            return httpx2.Response(200)

    slow = HttpPublisher(httpx2.AsyncClient(transport=Slow()), 0.05)
    with pytest.raises(FileUnreadable, match="too long"):
        await slow.read(STABLE, None)
    with pytest.raises(FileUnreadable):
        await publisher(lambda _: httpx2.Response(200)).read("https://a:b/", None)

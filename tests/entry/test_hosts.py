# SPDX-License-Identifier: MIT
"""Each of the cloud's names serves its own paths, and a name that is not the cloud's reaches
nothing (ai-platform's ADR-0022, decisions 1 and 2)."""

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rooms import KEYS as LIVEKIT_KEYS
from starlette.testclient import WebSocketDenialResponse
from starlette.types import Message, Scope

from ai_cloud.entry.api import ApiSecrets, create_app
from ai_cloud.entry.hosts import UNKNOWN_HOST, HostRouting, Kind, kind_of, names
from ai_cloud.shared.catalog import read_catalogs
from ai_cloud.shared.hostnames import hostname
from ai_cloud.shared.jose import SigningKeys

# A deployment's three names, as ADR-0022's decision 1 has them, under a name for examples.
PAGES = "https://cloud.example"
APP = "https://api.cloud.example"
DEVICES = "https://device.cloud.example/"
# The paths of each kind that answer without PostgreSQL or Redis, and what they answer.
SERVED = {
    Kind.PAGES: ("GET", "/join", 200),
    Kind.APP: ("GET", "/app/v1/account", 401),
    Kind.DEVICES: ("POST", "/device/token", 400),
}


type Cloud = Callable[[str], TestClient]


@pytest.fixture
def cloud(make_settings: Any, jwk_set: Callable[[int], str]) -> Cloud:
    """The api with three names, and a client that calls it at one of them. Its connections open
    as they are first used: these requests reach neither PostgreSQL nor Redis."""
    settings = make_settings(
        app_api={"address": APP},
        accounts={"join": {"address": PAGES}},
        devices={"server": DEVICES},
    )
    secrets = ApiSecrets(
        "postgresql://cloud@127.0.0.1:1/cloud",
        "redis://127.0.0.1:1/0",
        SigningKeys.from_jwk_set(jwk_set(1)),
        LIVEKIT_KEYS,
    )
    app = create_app(settings, secrets, read_catalogs())
    return lambda address: TestClient(app, base_url=address)


@pytest.mark.parametrize(
    ("address", "kind"), [(PAGES, Kind.PAGES), (APP, Kind.APP), (DEVICES, Kind.DEVICES)]
)
def test_each_name_serves_its_own_paths(cloud: Cloud, address: str, kind: Kind) -> None:
    client = cloud(address)
    for each, (method, path, status) in SERVED.items():
        response = client.request(method, path)
        if each is kind:
            assert response.status_code == status, path
        else:
            assert response.status_code == 404, path
            assert response.headers["content-type"] == "application/problem+json"
            assert response.json() == {"type": "about:blank", "title": "Not Found", "status": 404}
    assert client.get("/health").json() == {"status": "ok"}


def channel(address: str) -> str:
    """A major of the control channel that the cloud no longer speaks, at ``address``: Starlette's
    client reaches a WebSocket at ws://testserver unless it is given another."""
    return f"ws://{urlsplit(address).netloc}/device/v1/link"


def test_a_device_s_channel_is_on_its_name_alone(cloud: Cloud) -> None:
    # A major that the cloud no longer speaks, which it refuses before it reads anything.
    for address, status in ((DEVICES, 410), (APP, 404), (PAGES, 404)):
        connecting = cloud(address).websocket_connect(channel(address))
        with pytest.raises(WebSocketDenialResponse) as refused, connecting:
            pass
        assert refused.value.status_code == status


@pytest.mark.parametrize(
    "host",
    [
        "API.Cloud.Example",  # names are not case-sensitive (RFC 3986, 3.2.2)
        "api.cloud.example:443",
        "api.cloud.example.",  # the root's label, empty
    ],
)
def test_a_name_is_read_as_dns_reads_it(cloud: Cloud, host: str) -> None:
    response = cloud(APP).get("/app/v1/account", headers={"Host": host})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "host", ["evil.example", "cloud.example.evil.example", "127.0.0.1", "api.cloud.example:x", ""]
)
def test_another_name_reaches_nothing(cloud: Cloud, host: str) -> None:
    for path in ("/health", "/join", "/app/v1/account", "/device/token"):
        response = cloud(APP).get(path, headers={"Host": host})
        assert response.status_code == 400
        assert response.json()["detail"] == UNKNOWN_HOST
    connecting = cloud(DEVICES).websocket_connect(channel(DEVICES), headers={"Host": host})
    with pytest.raises(WebSocketDenialResponse) as refused, connecting:
        pass
    assert refused.value.status_code == 400


async def asked(
    served: dict[str, frozenset[Kind]], headers: list[tuple[bytes, bytes]]
) -> list[Message]:
    """What ``HostRouting`` answers a GET of /health with ``headers``, or ``passed`` if it
    passes it on."""
    sent: list[Message] = []

    async def app(scope: Scope, receive: Any, send: Any) -> None:
        sent.append({"type": "passed"})

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/health", "headers": headers}
    await HostRouting(app, served)(scope, receive, send)
    return sent


@pytest.mark.anyio
async def test_a_request_names_one_host() -> None:
    served = names([(Kind.PAGES, PAGES)])
    one = (b"host", b"cloud.example")
    assert await asked(served, [one]) == [{"type": "passed"}]
    # A request with none, or with two, is refused (RFC 9110, 7.2).
    for headers in ([], [one, one]):
        start, _ = await asked(served, headers)
        assert start["status"] == 400


@pytest.mark.anyio
async def test_what_is_not_a_request_passes() -> None:
    passed: list[str] = []

    async def app(scope: Scope, receive: Any, send: Any) -> None:
        passed.append(scope["type"])

    async def nothing(*_: Any) -> Any:
        raise AssertionError("nothing is read or sent")

    await HostRouting(app, {})({"type": "lifespan"}, nothing, nothing)
    assert passed == ["lifespan"]


@pytest.mark.parametrize(
    ("host", "name"),
    [
        ("cloud.example", "cloud.example"),
        ("Cloud.Example:8443", "cloud.example"),
        ("cloud.example.", "cloud.example"),
        ("127.0.0.1:8000", "127.0.0.1"),
        ("[::1]:8443", "::1"),
        ("[::1]", "::1"),
        ("cloud.example:", None),
        ("cloud.example:x", None),
        ("user@cloud.example", None),
        ("cloud example", None),
        ("clöud.example", None),
        ("[::1", None),
        ("", None),
    ],
)
def test_a_host_is_read_as_django_reads_one(host: str, name: str | None) -> None:
    assert hostname(host) == name


def test_a_name_may_serve_several_kinds() -> None:
    served = names(
        [
            (Kind.PAGES, "http://127.0.0.1:8000"),
            (Kind.APP, "http://127.0.0.1:8000"),
            (Kind.DEVICES, "https://Device.Cloud.Example./"),
            (Kind.APP, "https://[::1]:8443"),
        ]
    )
    assert served == {
        "127.0.0.1": frozenset({Kind.PAGES, Kind.APP}),
        "device.cloud.example": frozenset({Kind.DEVICES}),
        "::1": frozenset({Kind.APP}),
    }


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/app/token", Kind.APP),
        ("/app/revoke", Kind.APP),
        ("/app/v1/account", Kind.APP),
        ("/device/token", Kind.DEVICES),
        ("/device/v3/link", Kind.DEVICES),
        ("/join", Kind.PAGES),
        ("/.well-known/assetlinks.json", Kind.PAGES),
        ("/", Kind.PAGES),
        ("/apps", Kind.PAGES),
        ("/devices", Kind.PAGES),
        ("/health", None),
    ],
)
def test_a_path_is_of_one_kind(path: str, kind: Kind | None) -> None:
    assert kind_of(path) is kind


def test_every_route_of_the_api_is_on_the_api_s_names(cloud: Cloud) -> None:
    # FastAPI's description of the app, which it serves nowhere (test_api.py), holds each HTTP
    # route but the page and the files: any other page would show here.
    app: FastAPI = cloud(APP).app  # type: ignore[assignment]
    kinds = {path: kind_of(path) for path in app.openapi()["paths"]}
    assert {kind for path, kind in kinds.items() if path != "/health"} == {Kind.APP, Kind.DEVICES}
    assert kinds["/health"] is None

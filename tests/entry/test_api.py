# SPDX-License-Identifier: MIT
import asyncio
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rooms import KEYS as LIVEKIT_KEYS

from ai_cloud.entry.api import ApiSecrets, ApiServer, create_app, run
from ai_cloud.entry.http import HttpProtocol
from ai_cloud.shared.catalog import read_catalogs
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.jose import SigningKeys
from ai_cloud.shared.livekit import LiveKitKeys
from ai_cloud.updates import api as updates_api
from ai_cloud.updates.ports import Fetched

# Connections open as they are first used: none of these tests reaches either.
DATABASE = "postgresql://cloud:hunter2@127.0.0.1:1/cloud"
REDIS = "redis://127.0.0.1:1/0"


@pytest.fixture
def secrets(jwk_set: Callable[[int], str]) -> ApiSecrets:
    return ApiSecrets(DATABASE, REDIS, SigningKeys.from_jwk_set(jwk_set(1)), LIVEKIT_KEYS)


@pytest.fixture
def client(make_settings: Any, secrets: ApiSecrets) -> TestClient:
    settings = make_settings()
    return TestClient(
        create_app(settings, secrets, read_catalogs()), base_url=settings.app_api.address
    )


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_fastapi_s_description_is_not_served(client: TestClient, path: str) -> None:
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/problem+json"


def test_an_error_is_a_problem(make_settings: Any, secrets: ApiSecrets) -> None:
    settings = make_settings()
    app = create_app(settings, secrets, read_catalogs())

    @app.get("/app/broken")
    async def broken() -> None:
        raise RuntimeError("a bug")

    client = TestClient(app, base_url=settings.app_api.address, raise_server_exceptions=False)
    response = client.get("/app/broken")
    assert response.status_code == 500
    assert response.json() == {
        "type": "about:blank",
        "title": "Internal Server Error",
        "status": 500,
    }


def test_the_development_provider_is_on_where_it_is_configured(
    make_settings: Any, secrets: ApiSecrets, caplog: pytest.LogCaptureFixture
) -> None:
    create_app(
        make_settings(accounts={"development": {"enabled": False}}), secrets, read_catalogs()
    )
    assert "development provider" not in caplog.text
    create_app(make_settings(), secrets, read_catalogs())
    assert "the development provider is on" in caplog.text


def test_run_serves_as_the_settings_say(
    monkeypatch: pytest.MonkeyPatch, make_settings: Any, secrets: ApiSecrets
) -> None:
    served: list[ApiServer] = []
    monkeypatch.setattr(ApiServer, "run", lambda server, sockets=None: served.append(server))
    settings = make_settings(
        api={
            "host": "192.0.2.1",
            "forwarded_allow_ips": ["10.0.0.0/8"],
            "shutdown_timeout": 7,
            "max_request_target": 4000,
            "max_request_head": 9000,
            "max_request_fields": 50,
        }
    )
    run(settings, secrets, read_catalogs())
    [server] = served
    config = server.config
    assert isinstance(config.app, FastAPI)
    assert config.host == "192.0.2.1"
    assert config.port == 8000
    assert config.access_log is True
    assert config.forwarded_allow_ips == ["10.0.0.0/8"]
    assert config.log_config is None
    # A control channel's message has 1 MiB at most, and the cloud link pings on its own: the
    # cloud sends no Ping of WebSocket's (Frames, since 3.11).
    assert config.ws_max_size == 1 << 20
    assert config.ws_ping_interval is None
    # A connection that never closes holds the stop no longer than the configuration says.
    assert config.timeout_graceful_shutdown == 7
    # uvicorn's protocol on httptools, with the limits on what a request's head holds.
    assert config.http.func is HttpProtocol
    assert config.http.keywords == {"max_target": 4000, "max_head": 9000, "max_fields": 50}


def test_the_secrets_are_read_and_checked(
    make_settings: Any, jwk_set: Callable[[int], str]
) -> None:
    keys = jwk_set(2)
    named = {"AI_CLOUD_LIVEKIT_API_KEY": "key", "AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"}
    settings = make_settings()
    secrets = ApiSecrets.read(
        settings,
        {
            "AI_CLOUD_DATABASE_URL": DATABASE,
            "AI_CLOUD_REDIS_URL": REDIS,
            "AI_CLOUD_SIGNING_KEYS": keys,
            **named,
        },
    )
    assert (secrets.database_url, secrets.redis_url) == (DATABASE, REDIS)
    assert secrets.livekit == LiveKitKeys("key", "hunter2")
    # A configuration that names no LiveKit server reads no keys of one.
    unnamed = make_settings(livekit={"url": "", "api_url": ""})
    environ = {
        "AI_CLOUD_DATABASE_URL": DATABASE,
        "AI_CLOUD_REDIS_URL": REDIS,
        "AI_CLOUD_SIGNING_KEYS": keys,
    }
    assert ApiSecrets.read(unnamed, environ).livekit is None
    with pytest.raises(ConfigError, match="AI_CLOUD_LIVEKIT_API_KEY") as caught:
        ApiSecrets.read(settings, environ | {"AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"})
    assert "hunter2" not in str(caught.value)
    for environ, problem in (
        ({"AI_CLOUD_REDIS_URL": REDIS, "AI_CLOUD_SIGNING_KEYS": keys}, "AI_CLOUD_DATABASE_URL"),
        (
            {
                "AI_CLOUD_DATABASE_URL": "mysql://cloud:hunter2@db/cloud",
                "AI_CLOUD_REDIS_URL": REDIS,
                "AI_CLOUD_SIGNING_KEYS": keys,
            },
            "postgresql://",
        ),
        ({"AI_CLOUD_DATABASE_URL": DATABASE, "AI_CLOUD_SIGNING_KEYS": keys}, "AI_CLOUD_REDIS_URL"),
        ({"AI_CLOUD_DATABASE_URL": DATABASE, "AI_CLOUD_REDIS_URL": REDIS}, "SIGNING_KEYS"),
    ):
        with pytest.raises(ConfigError, match=problem) as caught:
            ApiSecrets.read(settings, environ | named)
        assert "hunter2" not in str(caught.value)


def test_a_redis_url_is_checked(make_settings: Any, secrets: ApiSecrets) -> None:
    with pytest.raises(ConfigError, match="AI_CLOUD_REDIS_URL must be") as caught:
        create_app(
            make_settings(),
            ApiSecrets(DATABASE, "http://:hunter2@cache", secrets.signing_keys, LIVEKIT_KEYS),
            read_catalogs(),
        )
    assert "hunter2" not in str(caught.value)


@pytest.mark.anyio
async def test_a_stop_does_not_wait_for_a_channel_s_file(
    make_settings: Any,
    database: str,
    redis_url: str,
    jwk_set: Callable[[int], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading = asyncio.Event()

    class Unanswering:
        """A publisher that takes the request, and never answers."""

        def __init__(self, *_: Any) -> None:
            pass

        async def read(self, address: str, etag: str | None) -> Fetched | None:
            reading.set()
            await asyncio.Event().wait()
            return None

    made: list[httpx2.AsyncClient] = []

    def reads() -> httpx2.AsyncClient:
        made.append(httpx2.AsyncClient())
        return made[-1]

    monkeypatch.setattr(updates_api, "HttpPublisher", Unanswering)
    monkeypatch.setattr(updates_api, "client", reads)
    channels = {"stable": "https://updates.example/v1/stable.json"}
    settings = make_settings(updates={"channels": channels, "channel_timeout": 60})
    app = create_app(
        settings,
        ApiSecrets(database, redis_url, SigningKeys.from_jwk_set(jwk_set(1)), LIVEKIT_KEYS),
        read_catalogs(),
    )
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    async with asyncio.timeout(5):
        await reading.wait()
    # Well within the read's own timeout.
    async with asyncio.timeout(5):
        await lifespan.__aexit__(None, None, None)
    # And the reads' client goes with them.
    [made_for_reads] = made
    assert made_for_reads.is_closed

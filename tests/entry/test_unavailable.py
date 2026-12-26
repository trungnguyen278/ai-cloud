# SPDX-License-Identifier: MIT
"""PostgreSQL that cannot serve, as the api answers it, in one place for every route: 503 with
no Retry-After, about:blank, as OAuth's temporarily_unavailable at its token endpoints, and as
the handshake's answer at the control channel (the app API, API and Its OAuth endpoints; the
cloud link, Getting a token and The control channel; docs/decisions/0029-a-database-that-
cannot-serve.md)."""

import logging
from typing import Any

import pytest
from app_api import Cloud, bearer, oauth_error, problem
from device import Device
from link import refused, served, token
from outage import DatabaseOutage, ended

from ai_cloud.shared import database
from ai_cloud.shared.problems import MEDIA_TYPE

pytestmark = pytest.mark.anyio


async def registered(cloud: Cloud) -> tuple[dict[str, Any], dict[str, Any], Device]:
    """A home with its owner's tokens, and a device registered into it."""
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    device = Device()
    await cloud.add_device(tokens, home, device)
    return tokens, home, device


async def cut(cloud: Cloud, outage: DatabaseOutage) -> None:
    """PostgreSQL gone: the connections that the api holds end, as when it stops, and none
    opens."""
    outage.cut()
    await ended(cloud.database, cloud.settings.database)


def errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


async def test_while_postgresql_cannot_be_reached_the_api_answers_503(
    make_cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """At a route of the API, and at each OAuth endpoint, which answers as OAuth does
    (RFC 6749, 5.2; RFC 7009, 2.2.1). Nothing is used up: once PostgreSQL can be reached, each
    answers as before. The engine's pool warns once, and says when it ends; nothing else is
    logged as an error."""
    caplog.set_level(logging.INFO, logger=database.__name__)
    outage = DatabaseOutage()
    outage.watch_api(monkeypatch)
    cloud = await make_cloud()
    tokens, home, device = await registered(cloud)
    path = f"/app/v1/homes/{home['id']}"
    await cut(cloud, outage)
    try:
        read = await cloud.http.get(path, headers=bearer(tokens))
        refreshed = await cloud.refresh(tokens["refresh_token"])
        revoked = await cloud.revoke(tokens["refresh_token"])
        issued = await cloud.device_token(device.assertion(cloud.token_endpoint))
    finally:
        outage.mend()
    problem(read, 503)
    assert "retry-after" not in read.headers
    for answer in (refreshed, revoked, issued):
        oauth_error(answer, "temporarily_unavailable", 503)
        assert "retry-after" not in answer.headers
    assert (await cloud.http.get(path, headers=bearer(tokens))).status_code == 200
    assert (await cloud.refresh(tokens["refresh_token"])).status_code == 200
    assert (await cloud.device_token(device.assertion(cloud.token_endpoint))).status_code == 200
    warned = [record for record in caplog.records if record.name == database.__name__]
    assert [record.levelno for record in warned] == [logging.WARNING, logging.INFO]
    assert errors(caplog) == []


async def test_while_postgresql_cannot_be_reached_a_device_s_connection_is_refused_with_503(
    make_cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The control channel's handshake answers it, as the API does, and the device connects
    again after its backoff (the cloud link, The control channel). Before, it answered 500,
    and logged it as the cloud's own failure."""
    outage = DatabaseOutage()
    outage.watch_api(monkeypatch)
    cloud = await make_cloud()
    _, _, device = await registered(cloud)
    access_token = await token(cloud, device)
    async with served(cloud) as url:
        await cut(cloud, outage)
        try:
            refusal = await refused(url, access_token)
        finally:
            outage.mend()
    assert refusal.status == 503
    assert refusal.headers["content-type"] == MEDIA_TYPE
    assert (refusal.body["type"], refusal.body["status"]) == ("about:blank", 503)
    assert "retry-after" not in refusal.headers
    assert errors(caplog) == []

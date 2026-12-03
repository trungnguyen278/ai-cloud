# SPDX-License-Identifier: MIT
"""The channels' publisher over HTTPS (platform/protocols/updates/README.md, Reading the
file): the host's certificate verified, redirects followed to ``https`` addresses only, and
a conditional request, whose ``304`` keeps the copy held.

Each request is made here, not by the client's defaults: it carries no cookie, no
identifier and no credential of the cloud's, and tells the host only the cloud's address
(Reading the file: "Nothing of the device or its owner goes in the request"). It asks for
the file as it is, without a content coding, so that what is read is bounded by the bytes
that arrive: a compressed body would grow as it is decoded, past what was counted. The reads
have a client of their own, ``client()``.
"""

import asyncio
import re
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx2

from ai_cloud.updates.domain.channels import LARGEST_FILE
from ai_cloud.updates.domain.errors import FileUnreadable
from ai_cloud.updates.ports import Fetched

# Redirects followed at most: Fetch's network error once "request's redirect count is 20"
# (fetch.spec.whatwg.org, HTTP-redirect fetch, read 2026-12-03), and httpx's default.
MAX_REDIRECTS = 20
# The statuses that redirect, with a Location (RFC 9110, 15.4).
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}
# An entity tag that the cloud can send back in If-None-Match: RFC 9110's entity-tag, without
# the obs-text that its etagc also allows (8.8.3, read 2026-12-03), which httpx2 takes from a
# response but cannot encode in a request. Any other tag is not kept: the next read asks
# without one.
_SENDABLE_TAG = re.compile(r'(?:W/)?"[!#-~]*"')


def client(transport: httpx2.AsyncBaseTransport | None = None) -> httpx2.AsyncClient:
    """A client for the channels' reads alone. Its connections are theirs, so that an answer
    that they hold takes none from the cloud's other reads, such as the accounts' of their
    keys; and its jar keeps no cookie, which a host's answers would set, for a host's
    requests carry none (an empty allow-list refuses every domain: CPython 3.14,
    http.cookiejar, ``DefaultCookiePolicy.is_not_allowed``). ``transport`` is a test's."""
    jar = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
    return httpx2.AsyncClient(cookies=jar, transport=transport)


class HttpPublisher:
    def __init__(self, http: httpx2.AsyncClient, timeout: float) -> None:
        """``timeout`` bounds a whole read, its redirects included, in seconds."""
        self._http = http
        self._timeout = timeout

    async def read(self, address: str, etag: str | None) -> Fetched | None:
        try:
            async with asyncio.timeout(self._timeout):
                return await self._read(httpx2.URL(address), etag)
        except TimeoutError:
            raise FileUnreadable("the read took too long") from None
        except (httpx2.HTTPError, httpx2.InvalidURL) as error:
            raise FileUnreadable(f"the read failed: {type(error).__name__}") from None

    async def _read(self, url: httpx2.URL, etag: str | None) -> Fetched | None:
        headers = _HEADERS if etag is None else {**_HEADERS, "If-None-Match": etag}
        for _ in range(MAX_REDIRECTS + 1):
            if url.scheme != "https":
                raise FileUnreadable("the address is not https")
            response = await self._http.send(
                httpx2.Request("GET", url, headers=headers), stream=True
            )
            try:
                status = response.status_code
                if status in _REDIRECTS and "Location" in response.headers:
                    url = url.join(response.headers["Location"])
                    continue
                if status == 304 and etag is not None:
                    return None
                if status != 200:
                    raise FileUnreadable(f"the publisher answered {status}")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise FileUnreadable("the file came in a content coding")
                return Fetched(await _bounded(response), _sendable(response.headers.get("ETag")))
            finally:
                await response.aclose()
        raise FileUnreadable("the publisher redirected too many times")


def _sendable(etag: str | None) -> str | None:
    """``etag`` if the cloud can send it back as it came; None otherwise."""
    return etag if etag is not None and _SENDABLE_TAG.fullmatch(etag) else None


async def _bounded(response: httpx2.Response) -> bytes:
    """The response's body, up to ``LARGEST_FILE`` bytes: ``FileUnreadable`` as soon as more
    arrive."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > LARGEST_FILE:
            raise FileUnreadable("the file is larger than the protocol allows")
    return bytes(body)

# SPDX-License-Identifier: MIT
"""Each of the cloud's names serves its own paths (ai-platform's ADR-0022, decisions 1 and 2):
the public pages theirs, the app API its own, and the cloud link its own. A request to a name
that is not the cloud's is refused, and one to a name for another's paths is not found, so that
a fault in a page's routes does not reach the API through it, and each name can move to a
process of its own."""

from collections.abc import Iterable, Mapping
from enum import Enum
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket

from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.hostnames import hostname
from ai_cloud.shared.problems import Problem


class Kind(Enum):
    """What a name serves, ADR-0022's decision 1."""

    PAGES = "pages"  # what anyone opens in a browser: /join, the files that open the app
    APP = "app"  # the app API: /app/token, /app/revoke, /app/v1/…
    DEVICES = "devices"  # the cloud link: /device/token, /device/v3/link


# Where each kind's paths begin, as ADR-0022's decision 1 lists them; every other path is a page.
_PREFIXES = {Kind.APP: "/app/", Kind.DEVICES: "/device/"}
# The process's own, for the containers' checks: it answers on each of its names.
_EVERY_NAME = frozenset({"/health"})

# Neither Django's nor Starlette's words: a refusal names no value that the request brought.
UNKNOWN_HOST = "this cloud does not serve the name that the request's Host gives"


def kind_of(path: str) -> Kind | None:
    """The kind of name that serves ``path``; ``None`` when each one does."""
    if path in _EVERY_NAME:
        return None
    for kind, prefix in _PREFIXES.items():
        if path.startswith(prefix):
            return kind
    return Kind.PAGES


def addresses(settings: CloudSettings) -> list[tuple[Kind, str]]:
    """The cloud's addresses, as its configuration names them, each with the kind it serves."""
    return [
        (Kind.PAGES, settings.accounts.join.address),
        (Kind.APP, settings.app_api.address),
        (Kind.DEVICES, settings.devices.server),
    ]


def names(addresses: Iterable[tuple[Kind, str]]) -> dict[str, frozenset[Kind]]:
    """Each name of ``addresses``, with what it serves: a name may serve more than one kind, as
    a developer's machine serves all three."""
    served: dict[str, set[Kind]] = {}
    for kind, address in addresses:
        name = hostname(urlsplit(address).netloc) or ""
        served.setdefault(name, set()).add(kind)
    return {name: frozenset(kinds) for name, kinds in served.items()}


class HostRouting:
    """Answers 400 to a request whose ``Host`` names none of ``served``, and 404 to one for a
    path that its name does not serve; passes the rest on. Django's ``ALLOWED_HOSTS`` and
    Starlette's ``TrustedHostMiddleware`` answer 400 too."""

    def __init__(self, app: ASGIApp, served: Mapping[str, frozenset[Kind]]) -> None:
        self.app = app
        self.served = dict(served)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        problem = self._problem(Headers(scope=scope).getlist("host"), scope["path"])
        if problem is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await WebSocket(scope, receive, send).send_denial_response(problem.response())
        else:
            await problem.response()(scope, receive, send)

    def _problem(self, hosts: list[str], path: str) -> Problem | None:
        # One Host, valid (RFC 9110, 7.2): a request with none or with several is refused.
        name = hostname(hosts[0]) if len(hosts) == 1 else None
        kinds = self.served.get(name) if name is not None else None
        if kinds is None:
            return Problem(400, UNKNOWN_HOST)
        kind = kind_of(path)
        if kind is not None and kind not in kinds:
            return Problem(404)
        return None

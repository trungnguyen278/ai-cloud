# SPDX-License-Identifier: MIT
"""``ai-cloud health``: whether the api on this machine serves, for its container's check
(deploy/compose.production.yaml). It asks for ``/health`` as one of the names that the api
serves, since the api answers 400 to any other (``entry/hosts.py``), at the address and port
that its configuration gives it."""

import http.client
import ipaddress

from ai_cloud.entry.hosts import addresses, names
from ai_cloud.entry.settings import CloudSettings

PATH = "/health"


class Unhealthy(Exception):
    """The api did not answer that it serves; the message names no value that it gave."""


def check(settings: CloudSettings) -> None:
    """Return once the api answers ``200`` for ``/health``; ``Unhealthy`` otherwise."""
    api = settings.api
    name = next(iter(names(addresses(settings))))
    connection = http.client.HTTPConnection(
        _reachable(api.host), api.port, timeout=api.health_timeout
    )
    try:
        connection.request("GET", PATH, headers={"Host": f"[{name}]" if ":" in name else name})
        status = connection.getresponse().status
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise Unhealthy(f"the api does not answer: {reason}") from None
    except http.client.HTTPException:
        raise Unhealthy("the api's answer is not HTTP") from None
    finally:
        connection.close()
    if status != 200:
        raise Unhealthy(f"the api answered {status}")


def _reachable(host: str) -> str:
    """Where the api that listens on ``host`` is reached from its own machine: at the loopback
    when it listens on every address, as in its container."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if not address.is_unspecified:
        return host
    return "::1" if address.version == 6 else "127.0.0.1"

# SPDX-License-Identifier: MIT
"""``ai-cloud health api|worker|agent``: whether a process on this machine works, for its
container's check (deploy/compose.production.yaml).

The api's check asks for ``/health`` as one of the names that the api serves, since the api
answers 400 to any other (``entry/hosts.py``), at the address and port that its configuration
gives it. The worker serves nothing: it renews a file's time while its tasks run, its
``Heartbeat``, and its check reads how old that time is, as Kubernetes' own example of a
liveness command does with ``touch`` ("Configure Liveness, Readiness and Startup Probes",
kubernetes.io, 2026-12-23). The agent's check asks LiveKit Agents, which answers for it. A check
that passes may still have something to say of its process, which its container's state keeps
(``docker inspect``): the agent's, what the models took of the day's budget
(docs/decisions/0034-metering-and-the-daily-budget.md, decision 6)."""

import asyncio
import http.client
import ipaddress
import logging
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from ai_cloud.conversation.api import NO_MODEL, model_key, use_of_the_day
from ai_cloud.entry.hosts import addresses, names
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.database import DATABASE_URL_ENV, create_engine
from ai_cloud.shared.secrets import read_secret

PATH = "/health"
APPLICATION_NAME = "ai-cloud health"  # how its connection appears in PostgreSQL

# The worker's heartbeat, in the directory that Python's tempfile takes: /tmp in the
# container, a tmpfs of its own (deploy/compose.production.yaml).
HEARTBEAT_NAME = "ai-cloud-worker.beat"

log = logging.getLogger(__name__)


class Unhealthy(Exception):
    """The process did not show that it works; the message names no value that it gave."""


def heartbeat_path() -> Path:
    """Where the worker on this machine keeps its heartbeat."""
    return Path(tempfile.gettempdir(), HEARTBEAT_NAME)


def check_api(settings: CloudSettings) -> None:
    """Return once the api answers ``200`` for ``/health``; ``Unhealthy`` otherwise."""
    api = settings.api
    name = next(iter(names(addresses(settings))))
    host = {"Host": f"[{name}]" if ":" in name else name}
    _ask("api", api.host, api.port, PATH, api.health_timeout, host)


def check_worker(
    settings: CloudSettings,
    path: Path | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    """Return when the worker's heartbeat is at most ``[worker] heartbeat_timeout`` old;
    ``Unhealthy`` otherwise."""
    try:
        beat = (path or heartbeat_path()).stat().st_mtime
    except FileNotFoundError:
        raise Unhealthy("the worker has no heartbeat") from None
    except OSError as error:
        raise Unhealthy(f"the worker's heartbeat cannot be read: {_reason(error)}") from None
    age = clock() - beat
    if age > settings.worker.heartbeat_timeout:
        raise Unhealthy(f"the worker's heartbeat is {age:.0f} s old")


def check_agent(settings: CloudSettings) -> str | None:
    """Return once the agent answers ``200``: it is registered with LiveKit, or lost it less
    than 30 seconds ago (LiveKit Agents' health check, worker.py, 1.9.7); ``Unhealthy``
    otherwise. An agent without a model works, as it can: this says so. Of one that has a model,
    it says what the models took of the day's budget; or that it could not tell, which is
    PostgreSQL's to answer for, and not the agent's."""
    agent = settings.agent
    due = time.monotonic() + agent.health_timeout
    _ask("agent", agent.host, agent.port, "/", agent.health_timeout, {})
    if model_key(settings.conversation) is None:
        return NO_MODEL
    try:
        return asyncio.run(_use_of_the_day(settings, due - time.monotonic()))
    except Exception as error:
        return f"the day's use of the models cannot be read: {type(error).__name__}"


async def _use_of_the_day(settings: CloudSettings, timeout: float) -> str:
    engine = create_engine(read_secret(DATABASE_URL_ENV), settings.database, APPLICATION_NAME)
    try:
        async with asyncio.timeout(timeout):
            return await use_of_the_day(settings.conversation, engine)
    finally:
        await engine.dispose()


# Each process's check, by the role that ``ai-cloud health`` names: what it has to say of one
# that works, if anything.
CHECKS: dict[str, Callable[[CloudSettings], str | None]] = {
    "api": check_api,
    "worker": check_worker,
    "agent": check_agent,
}


def _ask(
    process: str, host: str, port: int, path: str, timeout: float, headers: dict[str, str]
) -> None:
    """Return once ``process``, which listens on ``host`` and ``port``, answers ``200`` for
    ``path`` within ``timeout``; ``Unhealthy`` otherwise."""
    connection = http.client.HTTPConnection(_reachable(host), port, timeout=timeout)
    try:
        connection.request("GET", path, headers=headers)
        status = connection.getresponse().status
    except OSError as error:
        raise Unhealthy(f"the {process} does not answer: {_reason(error)}") from None
    except http.client.HTTPException:
        raise Unhealthy(f"the {process}'s answer is not HTTP") from None
    finally:
        connection.close()
    if status != 200:
        raise Unhealthy(f"the {process} answered {status}")


class Heartbeat:
    """The worker's sign of life: the time of the file at ``path``, renewed every half of
    ``timeout``, as systemd asks of a service's keep-alives to its watchdog
    (sd_watchdog_enabled(3), 2026-12-23), so that one late renewal fails no check."""

    def __init__(self, path: Path, timeout: float) -> None:
        self._path = path
        self._timeout = timeout

    def beat(self) -> None:
        """Renew the heartbeat; ``OSError`` when it cannot be written."""
        self._path.touch()

    async def run(self, stop: asyncio.Event) -> None:
        """Renew the heartbeat until ``stop`` is set, then remove it: a worker that stops is
        not healthy. A renewal that fails is logged, and the check sees it."""
        try:
            while True:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self._timeout / 2)
                if stop.is_set():
                    return
                try:
                    self.beat()
                except OSError as error:
                    log.error(
                        "the worker's heartbeat cannot be written",
                        extra={"reason": _reason(error)},
                    )
        finally:
            with suppress(OSError):
                self._path.unlink(missing_ok=True)


def _reason(error: OSError) -> str:
    """The system's words for ``error``, which name no value."""
    return error.strerror or type(error).__name__


def _reachable(host: str) -> str:
    """Where a process that listens on ``host`` is reached from its own machine: at the loopback
    when it listens on every address, as in its container."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if not address.is_unspecified:
        return host
    return "::1" if address.version == 6 else "127.0.0.1"

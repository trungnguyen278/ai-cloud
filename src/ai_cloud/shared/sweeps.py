# SPDX-License-Identifier: MIT
"""The worker's sweeps: what each module lets go of once it is past its time, such as a session
left unused, or a challenge that expired (docs/decisions/0016-sweeps.md).

A module gives a ``Sweep``: its name, how often it runs, and what removes some of what is past
its time. The worker runs each in a ``Sweeper``, once as it starts, then every ``interval``
after the run before ends. A run removes ``batch_size`` rows at a time, a transaction each,
until a batch removes fewer, so that what a stopped worker left goes at its next start, however
long it was stopped.

Every worker runs every sweep. A sweep removes only what is past its time, and skips what
another transaction holds (``shared.database.delete_some``): two at once share the work, and
neither waits for the other, nor for the api.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from ai_cloud.shared.config import Settings

log = logging.getLogger(__name__)

# The most parameters that asyncpg binds to a statement: "the number of query arguments cannot
# exceed 32767" (asyncpg 0.32.0, protocol/prepared_stmt.pyx).
_ASYNCPG_MAX_ARGUMENTS = 32_767


class SweepsSettings(Settings):
    # Rows a sweep removes in one transaction: at most half of the parameters that asyncpg binds
    # to a statement, 16,383. ``delete_some`` binds one for each column of each row's primary
    # key, two in the widest that a sweep removes by, the first answers'.
    batch_size: Annotated[int, Field(ge=1, le=_ASYNCPG_MAX_ARGUMENTS // 2)]
    # Seconds a sweep waits after a run that failed, before it runs again.
    reconnect_delay: Annotated[float, Field(gt=0)]


@dataclass(frozen=True)
class Sweep:
    """What a module lets go of on a schedule. ``remove`` removes at most as many rows as it is
    given of what is past its time, in one transaction, and returns how many it removed."""

    # ``<module>.<what it removes>``, as a consumer's name.
    name: str
    # Seconds from the end of one run to the start of the next.
    interval: float
    remove: Callable[[int], Awaitable[int]]


class Sweeper:
    def __init__(self, sweep: Sweep, settings: SweepsSettings) -> None:
        self._sweep = sweep
        self._settings = settings

    async def run(self, stop: asyncio.Event) -> None:
        """Sweep until ``stop`` is set: at once, then every ``interval``, or ``reconnect_delay``
        after a run that failed."""
        name = self._sweep.name
        while not stop.is_set():
            removed = 0
            wait = self._sweep.interval
            try:
                batch = self._settings.batch_size
                while not stop.is_set():
                    count = await self._sweep.remove(batch)
                    removed += count
                    if count < batch:
                        break
            except Exception:
                log.warning("a sweep failed: it runs again", exc_info=True, extra={"sweep": name})
                wait = self._settings.reconnect_delay
            if removed:
                log.info(
                    "a sweep removed what was past its time",
                    extra={"sweep": name, "count": removed},
                )
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), wait)

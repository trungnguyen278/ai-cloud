# SPDX-License-Identifier: MIT
"""How the worker runs a sweep (docs/decisions/0016-sweeps.md): as it starts, then once its
interval has passed since the run before ended; a batch at a time until one finds fewer; again
soon after a failure, then at its interval; and it stops between two batches."""

import asyncio
import logging
from collections.abc import Callable, Iterable

import pytest
from events_module import until
from pydantic import ValidationError

from ai_cloud.shared.sweeps import Sweep, Sweeper, SweepsSettings

pytestmark = pytest.mark.anyio

LONG = 3600.0  # seconds no test waits
SHORT = 0.01
REMOVED = "a sweep removed what was past its time"


class Removing:
    """A sweep's work: each batch takes the next of ``counts``, then 0, and raises where a count
    is an exception. It records the limits it was given."""

    def __init__(self, counts: Iterable[int | Exception] = ()) -> None:
        self.counts = list(counts)
        self.limits: list[int] = []
        self.then: Callable[[], None] = lambda: None

    async def __call__(self, limit: int) -> int:
        self.limits.append(limit)
        self.then()
        found = self.counts.pop(0) if self.counts else 0
        if isinstance(found, Exception):
            raise found
        return found


def settings(batch_size: int = 2, reconnect_delay: float = LONG) -> SweepsSettings:
    return SweepsSettings(batch_size=batch_size, reconnect_delay=reconnect_delay)


async def running(sweeper: Sweeper, removing: Removing, calls: int) -> None:
    """Run ``sweeper`` until ``removing`` was called ``calls`` times, then stop it."""
    stop = asyncio.Event()
    task = asyncio.create_task(sweeper.run(stop))

    async def called() -> bool:
        return len(removing.limits) >= calls

    try:
        await until(called)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)


def removed(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == REMOVED]


async def test_a_sweep_runs_as_the_worker_starts_and_waits_for_its_interval() -> None:
    removing = Removing()
    await running(Sweeper(Sweep("tests.rows", LONG, removing), settings()), removing, 1)
    # It ran at once, and stopped while it waited, long before its interval.
    assert removing.limits == [2]


async def test_a_sweep_runs_again_once_its_interval_has_passed() -> None:
    removing = Removing()
    await running(Sweeper(Sweep("tests.rows", SHORT, removing), settings()), removing, 3)
    assert removing.limits[:3] == [2, 2, 2]


async def test_a_run_takes_batches_until_one_finds_fewer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    removing = Removing([2, 2, 1, 2])
    stop = asyncio.Event()
    task = asyncio.create_task(Sweeper(Sweep("tests.rows", LONG, removing), settings()).run(stop))

    async def ran() -> bool:
        return bool(removed(caplog))

    await until(ran)
    stop.set()
    await asyncio.wait_for(task, 5)
    # Three batches, the last finding fewer than batch_size; the fourth waits for the next run.
    assert removing.limits == [2, 2, 2]
    [said] = removed(caplog)
    assert (said.levelno, said.sweep, said.count) == (logging.INFO, "tests.rows", 5)


async def test_a_run_that_removes_nothing_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    removing = Removing()
    await running(Sweeper(Sweep("tests.rows", SHORT, removing), settings()), removing, 2)
    assert not [r for r in caplog.records if r.name == "ai_cloud.shared.sweeps"]


async def test_a_sweep_stops_between_two_batches() -> None:
    stop = asyncio.Event()
    removing = Removing([2, 2, 2])
    removing.then = stop.set
    await asyncio.wait_for(Sweeper(Sweep("tests.rows", LONG, removing), settings()).run(stop), 5)
    assert removing.limits == [2]


async def test_a_failed_sweep_runs_again_after_the_reconnect_delay(
    caplog: pytest.LogCaptureFixture,
) -> None:
    away = ConnectionError("PostgreSQL is away")
    removing = Removing([2, away, 1])
    sweeper = Sweeper(Sweep("tests.rows", LONG, removing), settings(reconnect_delay=SHORT))
    await running(sweeper, removing, 3)
    [failed] = [r for r in caplog.records if r.getMessage() == "a sweep failed: it runs again"]
    assert (failed.levelno, failed.sweep) == (logging.WARNING, "tests.rows")
    # With its traceback: the record carries the exception itself.
    assert isinstance(failed.exc_info, tuple)
    assert failed.exc_info[1] is away
    # What the failed run removed before it failed is said, as the next run's is.
    assert [said.count for said in removed(caplog)] == [2, 1]


async def test_a_sweep_waits_its_interval_again_once_a_run_after_a_failure_succeeds() -> None:
    removing = Removing([ConnectionError("PostgreSQL is away")])
    stop = asyncio.Event()
    sweeper = Sweeper(Sweep("tests.rows", LONG, removing), settings(reconnect_delay=SHORT))
    task = asyncio.create_task(sweeper.run(stop))

    async def ran_again() -> bool:
        return len(removing.limits) >= 2

    try:
        await until(ran_again)
        # Twenty reconnect delays: a sweep that kept waiting that little would run again.
        await asyncio.sleep(20 * SHORT)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert removing.limits == [2, 2]


def test_a_batch_binds_no_more_parameters_than_asyncpg_takes() -> None:
    # Two for each row of the first answers, whose key has two columns: asyncpg 0.32.0 binds
    # 32,767 at most (protocol/prepared_stmt.pyx).
    assert settings(batch_size=16_383).batch_size == 16_383
    with pytest.raises(ValidationError, match="less than or equal to 16383"):
        settings(batch_size=16_384)

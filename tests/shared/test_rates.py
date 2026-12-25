# SPDX-License-Identifier: MIT
import asyncio
import logging
import socket
from types import SimpleNamespace
from typing import Any

import pytest
import redis.asyncio
from redis import exceptions

from ai_cloud.shared import rates
from ai_cloud.shared.rates import (
    RateSettings,
    RatesUnavailable,
    RedisRateLimiter,
    TokenBucket,
    address_subject,
)


@pytest.mark.anyio
async def test_a_subject_acts_so_many_times_then_waits(redis_url: str) -> None:
    client = redis.asyncio.Redis.from_url(redis_url)
    try:
        limiter = RedisRateLimiter(client, ("test:", RateSettings(limit=4, period=60)))
        assert [await limiter.wait("a") for _ in range(4)] == [0, 0, 0, 0]
        waited = await limiter.wait("a")
        # The next is due when the first of the burst has aged a quarter of the period.
        assert 14.9 < waited <= 15
        # A refused action counts nothing, and another subject has its own share.
        assert 14.9 < await limiter.wait("a") <= 15
        assert await limiter.wait("b") == 0
        # Redis forgets a subject once its next action is due anyway.
        remaining = await client.pttl("test:a")
        assert 0 < remaining <= 60_000
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_the_steady_rate_comes_back(redis_url: str) -> None:
    client = redis.asyncio.Redis.from_url(redis_url)
    try:
        limiter = RedisRateLimiter(client, ("test:", RateSettings(limit=2, period=0.2)))
        assert [await limiter.wait("a") for _ in range(2)] == [0, 0]
        waited = await limiter.wait("a")
        assert 0 < waited <= 0.1
        # Waiting as long as it says is enough; asyncio may wake a timer tick early.
        await asyncio.sleep(waited + 0.05)
        assert await limiter.wait("a") == 0
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_an_action_counts_against_every_rate_or_none(redis_url: str) -> None:
    client = redis.asyncio.Redis.from_url(redis_url)
    try:
        limiter = RedisRateLimiter(
            client,
            ("test:person:", RateSettings(limit=2, period=60)),
            ("test:device:", RateSettings(limit=3, period=60)),
        )
        assert [await limiter.wait("p", "d") for _ in range(2)] == [0, 0]
        # The person's rate refuses, so the device's counts nothing: it takes one more.
        assert 29.9 < await limiter.wait("p", "d") <= 30
        assert await limiter.wait("q", "d") == 0
        # Then the device's refuses, so the person's counts nothing: it takes two still.
        assert 19.9 < await limiter.wait("r", "d") <= 20
        assert [await limiter.wait("r", "e") for _ in range(2)] == [0, 0]
        assert await limiter.wait("r", "e") > 0
        # Each key, its rate's own, goes once its next action is due anyway.
        assert 0 < await client.pttl("test:person:p") <= 60_000
        assert 0 < await client.pttl("test:device:d") <= 60_000
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_an_action_refused_waits_for_every_rate(redis_url: str) -> None:
    client = redis.asyncio.Redis.from_url(redis_url)
    try:
        limiter = RedisRateLimiter(
            client,
            ("test:person:", RateSettings(limit=1, period=10)),
            ("test:device:", RateSettings(limit=1, period=60)),
        )
        assert await limiter.wait("p", "d") == 0
        # Both refuse: the longer wait, the device's, is when both would take it.
        assert 59.9 < await limiter.wait("p", "d") <= 60
        # A subject for each rate, in their order.
        with pytest.raises(ValueError):
            await limiter.wait("p")
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("address", "subject"),
    [
        ("192.0.2.10", "192.0.2.10"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff::1", "2001:db8:1:2::/64"),
        ("::ffff:192.0.2.10", "192.0.2.10"),
        ("testclient", "testclient"),
    ],
)
def test_what_an_address_counts_as(address: str, subject: str) -> None:
    assert address_subject(address, 64) == subject


@pytest.mark.anyio
async def test_a_rate_that_cannot_be_counted_says_so() -> None:
    # A port that nothing listens on, as Redis's while it is down.
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    client = redis.asyncio.Redis(port=port, socket_connect_timeout=1)
    try:
        limiter = RedisRateLimiter(client, ("test:", RateSettings(limit=4, period=60)))
        with pytest.raises(RatesUnavailable) as unavailable:
            await limiter.wait("a")
        assert isinstance(unavailable.value.__cause__, redis.RedisError)
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_an_action_given_back_is_as_if_it_had_not_been(redis_url: str) -> None:
    client = redis.asyncio.Redis.from_url(redis_url)
    try:
        limiter = RedisRateLimiter(
            client,
            ("test:person:", RateSettings(limit=1, period=60)),
            ("test:device:", RateSettings(limit=2, period=60)),
        )
        assert [await limiter.wait("p", "d"), await limiter.wait("q", "d")] == [0, 0]
        assert await limiter.wait("r", "d") > 0
        await limiter.give_back("q", "d")
        # The person's next action was due now: nothing is left of the rate. The device's is
        # due an interval sooner, and goes then.
        assert await client.exists("test:person:q") == 0
        assert 29_000 < await client.pttl("test:device:d") <= 30_000
        # So the person acts again, and the device takes that one, and no more.
        assert await limiter.wait("q", "d") == 0
        assert await limiter.wait("r", "d") > 0
        # What counted nothing gives nothing back, and leaves no key.
        await limiter.give_back("s", "e")
        assert await client.exists("test:person:s", "test:device:e") == 0
    finally:
        await client.aclose()


class Scripts:
    """A Redis whose scripts fail with ``failure``, and answer 0 while there is none."""

    def __init__(self) -> None:
        self.failure: Exception | None = None

    def register_script(self, script: str) -> Any:
        async def run(*, keys: list[str], args: list[str]) -> int:
            if self.failure is not None:
                raise self.failure
            return 0

        return run


@pytest.mark.anyio
async def test_a_failure_of_the_rates_is_logged_as_it_starts_and_as_its_cause_changes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Once for each cause while it lasts, whether counting or giving back meets it, and once
    as the rates count again: what refuses every request is told, with no line for each,
    such as Redis's memory full, which nothing else of the cloud sees."""
    scripts = Scripts()
    client: Any = scripts
    limiter = RedisRateLimiter(client, ("test:", RateSettings(limit=1, period=60)))
    caplog.set_level(logging.INFO, logger=rates.__name__)

    def logged() -> list[tuple[int, str | None]]:
        said = [record for record in caplog.records if record.name == rates.__name__]
        return [(record.levelno, getattr(record, "cause", None)) for record in said]

    async def refused() -> None:
        with pytest.raises(RatesUnavailable):
            await limiter.wait("a")

    scripts.failure = exceptions.ConnectionError("Connection refused")
    await refused()
    await refused()
    with pytest.raises(RatesUnavailable):
        await limiter.give_back("a")
    assert logged() == [(logging.WARNING, "ConnectionError")]
    scripts.failure = exceptions.OutOfMemoryError(
        "command not allowed when used memory > 'maxmemory'"
    )
    await refused()
    assert logged()[1:] == [(logging.WARNING, "OutOfMemoryError")]
    scripts.failure = None
    assert await limiter.wait("a") == 0
    await limiter.give_back("a")
    assert logged()[2:] == [(logging.INFO, None)]
    scripts.failure = exceptions.ConnectionError("Connection refused")
    await refused()
    assert logged()[3:] == [(logging.WARNING, "ConnectionError")]


def test_a_bucket_takes_a_burst_then_its_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(rates, "time", SimpleNamespace(monotonic=lambda: now[0]))
    bucket = TokenBucket(10, 3)
    assert [bucket.take_now() for _ in range(3)] == [0, 0, 0]
    assert bucket.take_now() == pytest.approx(0.1)
    now[0] = 0.05
    assert bucket.take_now() == pytest.approx(0.05)
    now[0] = 0.1
    assert bucket.take_now() == 0
    # Never more than the burst, however long it waited.
    now[0] = 100
    assert [bucket.take_now() for _ in range(4)] == [0, 0, 0, pytest.approx(0.1)]


def test_a_cost_past_the_burst_waits_for_a_full_bucket_and_delays_what_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    monkeypatch.setattr(rates, "time", SimpleNamespace(monotonic=lambda: now[0]))
    bucket = TokenBucket(100, 50)
    assert bucket.take_now(30) == 0
    # Not until the bucket is full again; then the whole cost is taken.
    assert bucket.take_now(80) == pytest.approx(0.3)
    now[0] = 0.3
    assert bucket.take_now(80) == 0
    # What it lacked, 30, and then the next cost.
    assert bucket.take_now(1) == pytest.approx(0.31)


def test_a_bucket_is_full_once_what_it_lent_is_made_up(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    monkeypatch.setattr(rates, "time", SimpleNamespace(monotonic=lambda: now[0]))
    bucket = TokenBucket(10, 3)
    assert bucket.full()
    assert bucket.take_now(2) == 0
    assert not bucket.full()
    now[0] = 0.19
    assert not bucket.full()
    now[0] = 0.2
    assert bucket.full()

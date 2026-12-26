# SPDX-License-Identifier: MIT
"""Rate limits (SEC-15): how often one subject, an address say, may act, kept in Redis for
every process; and token buckets, for what one process takes of one connection.

The limit is the generic cell rate algorithm (GCRA), as the redis-cell module and many
API gateways apply it. A subject may act ``limit`` times in a ``period``, spread out or
in one burst, and never more on average. Redis keeps one value for each subject, the
time its next action is due at the steady rate, which expires once it is past. Redis's
clock decides, so that every process agrees.

An action may count against several rates at once, each for a subject of its own, such as
a person's and a device's: it takes from every one, in one step, or from none. An action that
did not happen after all, once counted, may be given back, as Bucket4j's ``addTokens`` returns
what a failed operation took ("Returning tokens back to the bucket", read 2026-12-25).

While Redis cannot count, ``RatesUnavailable`` says so, and every rate refuses the action
(docs/decisions/0027-rates-without-redis.md). Redis that refuses the cloud's credentials, or an
error of the rates' own, refuses it too, as the error that it is, which the server logs as its
own (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md).
"""

import asyncio
import ipaddress
import logging
import time
from typing import Annotated, Any, Protocol

from pydantic import Field
from redis.asyncio import Redis
from redis.commands.core import AsyncScript
from redis.exceptions import RedisError

from ai_cloud.shared.config import Settings
from ai_cloud.shared.outages import OutageLog
from ai_cloud.shared.redis import unreachable

log = logging.getLogger(__name__)

_MICROSECONDS = 1_000_000

# KEYS: a key for each rate, its subject's. ARGV: for each, in the same order, the period and
# the interval between two actions at the steady rate, both in microseconds. Answers 0 when
# every rate takes the action, and counts it in each; otherwise the microseconds until all of
# them would, and counts it in none. One script, since "Redis guarantees the script's atomic
# execution" (Redis, Scripting with Lua, read 2026-12-25): no other client reads or counts
# between its reads and its writes.
_GCRA = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000000 + tonumber(time[2])
local wait = 0
local dues = {}
for i = 1, #KEYS do
  local period = tonumber(ARGV[2 * i - 1])
  local interval = tonumber(ARGV[2 * i])
  local due = tonumber(redis.call('GET', KEYS[i]) or now)
  if due < now then due = now end
  dues[i] = due + interval
  wait = math.max(wait, dues[i] - period - now)
end
if wait > 0 then return math.ceil(wait) end
for i = 1, #KEYS do
  local keep = math.ceil((dues[i] - now) / 1000)
  redis.call('SET', KEYS[i], string.format('%.0f', dues[i]), 'PX', keep)
end
return 0
"""

# KEYS and ARGV as _GCRA's. Takes one action back from each rate, as if it had not been: the
# next is due one interval sooner. One that is due by now is past, and expires, as Bucket4j's
# addTokens never fills a bucket past its capacity (BucketState64BitsInteger, read 2026-12-25):
# a give-back may make room for a later action instead, by as long as the rate, without the
# action, would have stood full while it was in flight: at most that time, and one interval.
_GIVE_BACK = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000000 + tonumber(time[2])
for i = 1, #KEYS do
  local due = tonumber(redis.call('GET', KEYS[i]))
  if due then
    due = due - tonumber(ARGV[2 * i])
    if due > now then
      local keep = math.ceil((due - now) / 1000)
      redis.call('SET', KEYS[i], string.format('%.0f', due), 'PX', keep)
    else
      redis.call('DEL', KEYS[i])
    end
  end
end
return 0
"""


class RateSettings(Settings):
    # How many times one subject may act in a period.
    limit: Annotated[int, Field(ge=1)]
    # The period, in seconds.
    period: Annotated[float, Field(gt=0)]


class AddressRateSettings(RateSettings):
    # The prefix by which IPv6 addresses count: one host is commonly given a whole /64,
    # and would otherwise have as many addresses as it likes.
    ipv6_prefix: Annotated[int, Field(ge=1, le=128)]


class RatesUnavailable(Exception):
    """What counts the rates cannot answer now, such as Redis while it is down: one of the
    errors that ``shared.redis.unreachable`` says are an outage."""


class RateLimiter(Protocol):
    async def wait(self, *subjects: str) -> float:
        """0 if each of ``subjects`` may act now under its rate, which counts in each;
        otherwise the seconds until all of them may, and nothing counts.
        ``RatesUnavailable`` if nothing can be counted now; another error if the deployment
        or the rates are wrong."""
        ...

    async def give_back(self, *subjects: str) -> None:
        """Take back an action that ``wait`` counted for ``subjects``, which did not happen
        after all. ``RatesUnavailable`` if it cannot be now: the action stays counted."""
        ...


class RedisRateLimiter:
    """Rates in Redis, one for each of ``rates``: a prefix of its subjects' keys and its
    settings. ``wait`` takes a subject for each, in the same order, and counts the action in
    every rate, or in none.

    An outage of Redis is logged once for each cause while it lasts, and as it ends: what
    makes the rates refuse is not always seen elsewhere, such as Redis's memory full. Any other
    error of Redis's, such as a script's own or a permission that the cloud lacks, is passed on
    as it is (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""

    def __init__(self, redis: Redis, *rates: tuple[str, RateSettings]) -> None:
        self._script = redis.register_script(_GCRA)
        self._giving_back = redis.register_script(_GIVE_BACK)
        self._prefixes = [prefix for prefix, _ in rates]
        self._args: list[str] = []
        for _, settings in rates:
            period = settings.period * _MICROSECONDS
            self._args += [f"{period:.3f}", f"{period / settings.limit:.3f}"]
        self._outage = OutageLog(
            log,
            "the rates cannot count: each request that they rate is refused",
            "the rates count again",
        )

    async def wait(self, *subjects: str) -> float:
        waited = await self._run(self._script, subjects)
        return int(waited) / _MICROSECONDS

    async def give_back(self, *subjects: str) -> None:
        await self._run(self._giving_back, subjects)

    async def _run(self, script: AsyncScript, subjects: tuple[str, ...]) -> Any:
        # ValueError unless there is a subject for each rate.
        keys = [prefix + subject for prefix, subject in zip(self._prefixes, subjects, strict=True)]
        try:
            answer = await script(keys=keys, args=self._args)
        except RedisError as error:
            if not unreachable(error):
                raise
            self._outage.failed(error, type(error).__name__)
            raise RatesUnavailable("the rates cannot be counted now") from error
        self._outage.served()
        return answer


class TokenBucket:
    """A token bucket, in this process: ``rate`` tokens a second, in bursts of up to
    ``burst``. What costs more than a burst waits for a full bucket, and what it lacks then
    delays what follows."""

    def __init__(self, rate: float, burst: int) -> None:
        self.rate = rate
        self.burst = burst
        self._tokens = float(burst)
        self._at = time.monotonic()

    def take_now(self, cost: float = 1) -> float:
        """0 once ``cost`` is taken, if the bucket holds it, or is full; otherwise the seconds
        until it will, and nothing is taken."""
        self._refill()
        needed = min(cost, self.burst)
        if self._tokens >= needed:
            self._tokens -= cost
            return 0
        return (needed - self._tokens) / self.rate

    async def take(self, cost: float = 1) -> None:
        """Wait for ``cost``, then take it."""
        while (wait := self.take_now(cost)) > 0:
            await asyncio.sleep(wait)

    def full(self) -> bool:
        """Whether the bucket holds a whole burst again: what took from it left no trace."""
        self._refill()
        return self._tokens >= self.burst

    def _refill(self) -> None:
        now = time.monotonic()
        self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
        self._at = now


def address_subject(address: str, ipv6_prefix: int) -> str:
    """What ``address`` counts as for a rate: an IPv4 address itself, an IPv6 address
    by its network of ``ipv6_prefix`` bits. Anything else, such as a Unix socket's
    name, counts as it is."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network((ip, ipv6_prefix), strict=False))

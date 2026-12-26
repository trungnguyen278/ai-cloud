# 0027 — Rates without Redis: every rate refuses, with 503 and no Retry-After

- **Status:** Accepted, 2026-12-25: technical decisions delegated to the assistant by the coordinator's brief on the app API 1.22.
- **Date:** 2026-12-25
- **Amended by:** [0029](0029-a-database-that-cannot-serve.md), 2026-12-26: Redis that serves as a replica, `READONLY` or `MASTERDOWN`, counts as Redis that cannot be reached (decision 1); one handler answers the rates, Redis and PostgreSQL alike, and the OAuth endpoints are marked, not caught in each route (decision 3); PostgreSQL's outage is logged by the engines' pools, as the rates log Redis's (decision 4).
- **Amended by:** [0030](0030-an-outage-told-from-a-store-set-up-wrong.md), 2026-12-26: `RatesUnavailable` says that Redis cannot serve now, and any other error of Redis's is passed on as it is (decision 1); the rates warn once for each cause while their failure lasts, and of an outage only (decision 4).

## Context

- **Every rate of the cloud counts in Redis** (`shared/rates.py`; Redis "holds only what can be lost: caches, rate limits, presence, the queue", ADR-0008): the nonces' and the invitation codes' for each account, the challenges' for each account, the tokens' for each address, the control channel's connections for each device, and, from the app API 1.22, the requests relayed to the devices, for each account and for each device (ai-platform's [ADR-0034](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0034-limits-on-relayed-requests.md)).
- **What the cloud did while Redis could not count** differed by endpoint: the control channel answered `503` with no `Retry-After` (ADR-0012, decision 3), and every other endpoint answered a bare `500`, since `RatesUnavailable` reached the server's handler of errors no route expected.
- **The protocols leave it to the cloud:** neither the app API nor the cloud link names what a rate does when it cannot count. The cloud link has the device, after any refusal of the token endpoint but its named ones, and after a `503` of the control channel, try again "after the backoff, and no sooner than `Retry-After` if the answer has one" (its Tokens from the server and The control channel, ai-platform 9b65167). The app API reads a `5xx` to a relayed request as an outcome unknown, and has the app read the device again.
- **What each rate guards** (SEC-15, SEC-16):
  - the nonces and the tokens' first uses are kept in Redis, as the presence, the sessions and the relay of the requests are: none of those endpoints can serve its request without Redis;
  - the invitation codes' rate bounds who guesses a code, and the device relay's rate bounds how many set-up codes someone in a device's radio range can try (the app API's Limits);
  - the challenges, kept in PostgreSQL, are the one request that could be served, but the device that a challenge registers needs a token next, which needs Redis.
- **Prior art, read 2026-12-25:**
  - Envoy's rate limit filter lets a deployment choose, with `failure_mode_deny`, a boolean that is false unless set: "When it is set to true, Envoy will not allow traffic in case of communication failure between rate limiting service and the proxy", and answers then with `status_on_error`, whose "default status is 500" ([`rate_limit.proto`](https://www.envoyproxy.io/docs/envoy/latest/api-v3/extensions/filters/http/ratelimit/v3/rate_limit.proto)).
  - Kong's rate limiting plugin proxies requests anyway while its store is unreachable (`fault_tolerant`, true by default), "effectively disabling the rate-limiting function"; set to false, "the clients will see 500 errors" ([Kong](https://developer.konghq.com/plugins/rate-limiting/reference/)).
  - Stripe fails open: "if Redis were to go down, requests wouldn't be affected", with errors caught "at all levels so that any coding or operational errors would fail open" ([Scaling your API with rate limiters](https://stripe.com/blog/rate-limiters), 2017-03-30).
  - django-ratelimit fails closed by default: `RATELIMIT_FAIL_OPEN`, "Whether to allow requests when the cache backend fails", "Defaults to False" ([its settings](https://django-ratelimit.readthedocs.io/en/stable/settings.html)).
  - redis-py 8.2.1, the cloud's, says that Redis cannot be reached with `ConnectionError`, whose subclasses include `MaxConnectionsError` for a pool with no connection left, and `TimeoutError`, both `RedisError`s apart from Python's own (`redis/exceptions.py`). The api's client tries each command once: `Redis.from_url`, which `create_redis` calls without a `retry`, builds the client's pool first, so the constructor's default of 10 tries again goes only into a pool that the constructor makes itself (`redis/asyncio/client.py`), and each connection, given no `retry` and `retry_on_timeout` false, takes `Retry(NoBackoff(), 0)` (`redis/asyncio/connection.py`); both read 2026-12-25 in the installed package.
  - Bucket4j gives back what an operation that did not happen took ("Returning tokens back to the bucket", its reference), and never fills a bucket past its capacity (`BucketState64BitsInteger.addTokens`), both read 2026-12-25.
  - RFC 9110 gives `503` to a server that "is currently unable to handle the request due to a temporary overload or scheduled maintenance", which "MAY send a Retry-After header field"; sent with a `503`, `Retry-After` "indicates how long the service is expected to be unavailable to the client" (§15.6.4, §10.2.3). RFC 6749 names `temporarily_unavailable` for a server "currently unable to handle the request due to a temporary overloading or maintenance of the server" (§4.1.2.1), which the cloud link's token endpoint already answers with its `429`.

## Decision

1. **Every rate refuses while it cannot count:** the request gets `503`, before anything else is done for it, counts nowhere, and is kept under no `Idempotency-Key`; a Drop In asked for is forgotten, as when the device refuses it. `RatesUnavailable`, which `RedisRateLimiter.wait` raises for any error of Redis, says so to the routes.
   - **Redis that cannot be reached answers alike, wherever the request meets it:** redis-py's `ConnectionError` and `TimeoutError` (`shared/redis.py`'s `UNREACHABLE`) give the same `503` with no `Retry-After`, whether at a read before the rates, such as the device's presence, or after they have counted, at the nonces' or the assertions' store or the relay to the device. The Drop In asked for is forgotten then too.
   - **What was not done is given back:** an action that the rates counted, and that Redis then did not carry, or that the device's session refused unsent, is taken back from every rate (`RateLimiter.give_back`, as Bucket4j's `addTokens`), so that it counts for none, as the app API 1.22 has it ("It counts once the cloud sends it", How often a device is asked). While the rates cannot give it back, it stays counted, which errs toward the rates.
2. **With no `Retry-After`,** as ADR-0012 decided for the control channel: nobody knows how long Redis stays away, and without one a device waits for its backoff, whose jitter spreads a fleet's next tries, and the app answers a `5xx` as its protocol has it.
3. **As each endpoint names a refusal:**
   - the app API answers `503`, `about:blank`, in the handlers of `shared/problems.py`, one for the rates and one for Redis that cannot be reached, so that every rate and every read of Redis of every module, today's and the next, answers so without a route of its own;
   - the cloud link's token endpoint answers `503` `temporarily_unavailable`, the OAuth error that its `429` already gives, as the accounts' token endpoint answers a provider that cannot be reached; the accounts' token endpoint answers so too while the nonces' store cannot be reached;
   - the control channel keeps its `503` (ADR-0012, decision 3).
4. **Logged by the rates, not for each request:** a fleet would fill the logs while Redis is away. `RedisRateLimiter` warns as its failure starts, and each time its cause changes, with the error and its class, and says when the rates count again: what makes them refuse is not always seen elsewhere, such as an error of the script, Redis's memory full, a permission that it lacks, or a pool with no connection left. A read of Redis that cannot reach it is not logged, since the api's own listeners on Redis already warn of it.
5. **A rate that should let requests through while it cannot count** needs a decision of its own, which says why what it guards may go unguarded.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Fail open, as Stripe and Kong by default | The endpoints that need Redis fail next anyway, after work done for nothing; and the invitation codes' and the set-up codes' bounds (SEC-15, SEC-16) would go while Redis is away, which anyone who can make it fail could choose. |
| Fail open for the challenges alone | Its device cannot get a token without Redis, so the registration stops one step later, with a challenge spent. |
| `503` with a `Retry-After` from a setting | A guess stated as a fact: with a `503`, RFC 9110 has it say "how long the service is expected to be unavailable", which nobody knows here, and every device would come back at the same second. |
| Keep the bare `500` | It reads as the cloud's fault, not as a passing outage, and differs from the control channel's `503` for the same cause. |

## Consequences

- Positive: one answer for one cause on every endpoint, which the app and the devices already handle; no bound of SEC-15 or SEC-16 lapses while Redis is away.
- Negative / accepted trade-offs:
  - while Redis is away, the challenges are refused too, though PostgreSQL could serve them;
  - a request waits once for each call that it makes to Redis while Redis is away, since the api's client tries each command once: a connection that Redis's host refuses answers `503` as the refusal comes (about 2 s after the attempt on Windows, measured 2026-12-25), and a host that does not answer holds each call for `[redis] connect_timeout` or `timeout`, 5 s each in `config/base.toml`. A relay that counted and then meets such a host waits about 10 s, 5 s for its `PUBLISH`, inside `device_answer_timeout`'s 10 s, and 5 s for the give-back that fails, then answers `503`, still counted; a Drop In whose room took more than 5 s of that deadline to open meets the deadline first, with `504`;
  - a relay that timed out may still have reached the device, and is given back though it was asked: a narrow window, which errs toward the person;
  - a give-back can make room for a later action instead, as Bucket4j's cap has it: by as long as the rate, without the action, would have stood full while the action was in flight, so by at most that time and at most one interval.
- Follow-up: whether `[redis]`'s timeouts, 5 s to connect and 5 s for an answer, suit the request paths, which wait that long for each call to Redis while its host does not answer, is a setting that every use of Redis shares, and wants a decision of its own.

## References

- ai-platform's `protocols/cloud/README.md`: Tokens from the server, The control channel; `protocols/app/README.md`: Updating a device, How often a device is asked, Limits, Security and privacy (ai-platform 9b65167, read 2026-12-25).
- [ADR-0008](0008-data-and-tokens.md); [ADR-0012](0012-what-one-device-can-exhaust.md), decision 3.
- The sources above, read 2026-12-25: RFC 9110 and RFC 6749 at rfc-editor.org, Envoy's docs of 1.41.0-dev, Kong's plugin reference, django-ratelimit's stable docs, redis-py 8.2.1's source, Bucket4j's reference and source.

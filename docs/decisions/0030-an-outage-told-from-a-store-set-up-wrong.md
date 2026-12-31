# 0030 — An outage told from a store set up wrong: only an outage answers 503, each cause warned of once

- **Status:** Accepted, 2026-12-26: technical decisions delegated to the assistant by the coordinator's brief on the app API 1.24 and #87's follow-ups.
- **Date:** 2026-12-26
- **Amends:** 0027, decision 1: `RatesUnavailable` says that Redis cannot serve now, not that any of its errors happened, and any other error of Redis's is passed on as it is; decision 4: the rates warn once for each cause while their failure lasts, not each time its cause changes, and of an outage only. 0029, decision 1: a certificate of PostgreSQL's that does not verify is no outage; decision 2: Redis's memory full counts as Redis that cannot serve, and Redis that refuses the cloud's credentials or whose certificate does not verify does not; decision 3: the one handler passes on what is no outage; decision 4: the pool warns once for each cause while it gives no connection.

## Context

- **The review of #87 found four gaps** in ADR-0029 as built (2026-12-26):
  1. the pool warned again each time its cause changed, so that two causes taking turns, as a host that answers nothing gives its connections' `connect_timeout` and the pool's own `pool_timeout` under load, warned at each request;
  2. a password that Redis refuses answered `503` for ever, read by the app and the devices as an outage that passes: redis-py raises `AuthenticationError`, a `ConnectionError`, which `UNREACHABLE` counted;
  3. Redis's memory full answered `500` at the nonces' and assertions' stores, and `503` at the rates, which counted any error of Redis's;
  4. a certificate of PostgreSQL's that does not verify counted as an outage, since `ssl.SSLCertVerificationError` is an `OSError`, which the pool counts whole.
- **The app API 1.24 names the `503`** "while a store of the cloud's that it needs cannot serve it now, out of reach or with no answer in time", which the app sends again after (ai-platform 3c896ae, `protocols/app/README.md`, read 2026-12-26). A store set up wrong is mended by no wait.
- **What redis-py raises** (8.2.1, read in its sources 2026-12-26): `AuthenticationError` and `AuthorizationError` are `ConnectionError`s, and carry `ExceptionType.AUTH`, as `NoPermissionError` does (`redis/exceptions.py`); its parser raises `AuthenticationError` for `WRONGPASS`, `NOAUTH` and a password given to a Redis that has none (`redis/_parsers/base.py`); its asyncio cluster client does not fail over for them, since they "subclass ConnectionError but cannot be repaired by a failover" (`redis/asyncio/cluster.py`). Its connection raises a `ConnectionError` from the `OSError` that opening it met, `ssl`'s certificate error included (`redis/asyncio/connection.py`, `AbstractConnection.connect`). `OutOfMemoryError` is a `ResponseError`, for `OOM`.
- **What Redis does at its `maxmemory`** (8.12.2, read 2026-12-26): with `noeviction`, the default, or with no key to evict, it replies an error "to commands that would use more memory" and goes on serving reads (`redis.conf`, `maxmemory-policy`). A script meets it at its first write (`src/script.c`, `scriptVerifyOOM`, `shared.oomerr`), and its reply keeps the code, `-OOM` (`src/script_lua.c`, `luaPushErrorBuff`), so the rates' scripts raise `OutOfMemoryError` too. Every key of the cloud's in Redis expires.
- **What asyncpg raises** (0.32, read in its sources 2026-12-26): with `ssl=verify-ca` or `verify-full`, the TLS handshake's error as `ssl` raises it, retried only under `prefer` (`asyncpg/connect_utils.py`, `_create_ssl_connection`), and a bare `ConnectionError` for a server that refuses TLS ("rejected SSL upgrade").

## Decision

1. **Only a store that cannot serve now answers `503`; a store set up wrong fails as the cloud's own error,** `500`, which the server logs for each request, as ADR-0029 has a password that PostgreSQL refuses:
   - **Redis that refuses the cloud's credentials:** `AuthenticationError` and `AuthorizationError` (`shared/redis.py`'s `MISCONFIGURED`), though `ConnectionError`s;
   - **a certificate that does not verify,** by its name, its issuer or its dates: redis-py's `ConnectionError` raised from `ssl.SSLCertVerificationError`, and asyncpg's `ssl.SSLCertVerificationError`, though an `OSError`;
   - **still an outage:** any other TLS error, and a server that refuses TLS, which their types do not tell from a connection cut during the handshake; and a unix socket that is missing, which a Redis that restarts shows too, though redis-py's `retry.py` gives up on `ENOENT`.
2. **Redis's memory full is Redis that cannot serve now:** `OutOfMemoryError` joins `UNREACHABLE`, at every store and rate alike. Keys expire, so waiting mends it, as it does PostgreSQL's class `53`, which ADR-0029 counts.
3. **Each store's client says what is an outage, at its source:** `shared/redis.py`'s `unreachable` and `shared/database.py`'s `_cannot_serve`.
   - **The rates** raise `RatesUnavailable` only for an outage. They pass any other error of Redis's on as it is: the request is still refused, now with `500`, as the error that it is.
   - **The one handler,** `unavailable` in `shared/problems.py`, is looked up by the error's type, which cannot tell a certificate's error. It asks `cannot_serve`, and passes on what is no outage to the server's handler for `Exception`.
   - **The control channel's handshake** asks the same `cannot_serve`.
4. **Each outage is warned of once for each cause while it lasts,** however its causes take turns, and its end once: `shared/outages.py`'s `OutageLog`, for the pool and the rates. A cause is a type or a SQLSTATE, of which there are few, and names no value.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Count every `ConnectionError` and `OSError`, as before | A password changed wrong, or a certificate renewed wrong, answers `503` for ever: the app and the devices wait on an outage that never ends, and the logs hold one warning. HikariCP and Spring choose by SQLSTATE, and redis-py's cluster client by type, for the same reason. |
| A handler of its own for `MISCONFIGURED` | Starlette finds handlers by the error's type, which does not tell a certificate's error, wrapped in a `ConnectionError`; the control channel needs the same answer, outside any handler. One predicate serves both. |
| `500` for Redis's memory full, as at the stores before | Redis mends it itself, as keys expire, and the protocol's `503` says to send again; the rates already answered `503`, so one request met two answers for one cause. |
| Warn again after a time, as a rate-limited logger does | A new cause would wait for the time to pass, and an old one would be warned of again during one outage. A set of the causes met is bounded by their few kinds. |
| Read `ENOENT` as set up wrong, as redis-py's `retry.py` does | A Redis that restarts removes its socket file for a moment: an outage that passes. |

## Consequences

- Positive: a store set up wrong is seen as the error that it is, with its traceback, at each request, and the app and the devices are not told to wait on it; Redis's memory full answers one way wherever a request meets it; a pool or the rates under an outage write one warning for each cause, not one for each request.
- Negative / accepted trade-offs:
  - an error of the rates' own, such as their script's, answers `500`, not `503`, and is logged at each request rather than once: it is a bug, which waiting does not mend;
  - a Drop In whose rate fails with such an error ends with `error`, as at any failure of the cloud's own, rather than being forgotten. A retry with its `Idempotency-Key` makes a new one all the same, since a Drop In that ended before its device joined is no key's first answer, unless the store fails that end too: the retry is then told that the first request still runs, until the sweep ends it (`abandoned_after`) (corrected on 2026-12-31: this said that the retry gets the ended one);
  - a TLS error other than a certificate's, such as a server with no TLS, still answers `503`, warned of once.
- Follow-up: none.

## References

- The review of #87, findings 1 to 4 (2026-12-26).
- ai-platform 3c896ae (`app/v1.24`): `protocols/app/README.md`.
- redis-py 8.2.1: `redis/exceptions.py`, `redis/_parsers/base.py`, `redis/asyncio/connection.py`, `redis/asyncio/cluster.py`, `redis/retry.py`.
- Redis 8.12.2: `redis.conf` (`maxmemory-policy`), `src/script.c`, `src/script_lua.c`.
- asyncpg 0.32: `asyncpg/connect_utils.py`.
- ADR-0027; ADR-0029.

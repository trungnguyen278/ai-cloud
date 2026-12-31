# 0029 — PostgreSQL that cannot serve, and Redis that serves as a replica: 503 with no Retry-After, answered in one place

- **Status:** Accepted, 2026-12-26: technical decisions delegated to the assistant by the coordinator's brief on PostgreSQL down and #86's follow-ups.
- **Date:** 2026-12-26
- **Amends:** 0027, decision 1: Redis that serves as a replica, `READONLY` or `MASTERDOWN`, counts as Redis that cannot be reached; decision 3: one handler answers the rates, Redis and PostgreSQL alike, and the OAuth endpoints are marked, not caught in each route; decision 4: the engines' pools log PostgreSQL's outage as the rates log Redis's.
- **Amended by:** [0030](0030-an-outage-told-from-a-store-set-up-wrong.md), 2026-12-26: a certificate of PostgreSQL's that does not verify is no outage (decision 1); Redis's memory full counts as Redis that cannot serve, and Redis that refuses the cloud's credentials or whose certificate does not verify does not (decision 2); the one handler passes on what is no outage (decision 3); the pool warns once for each cause while it gives no connection (decision 4).

## Context

- **Every endpoint answered a bare `500` while PostgreSQL could not serve,** and the server logged each as its own failure: a connection refused or never answered, a name that resolves to nothing, every connection of the pool busy, a connection lost, a statement with no answer within `command_timeout`. The control channel answered `500` too, and logged it as a connection it could not open.
- **The protocols name the answer** (ai-platform c4776de, read 2026-12-26):
  - the app API's OAuth endpoints answer `400`, `401`, or `503` `temporarily_unavailable` while "the cloud cannot serve the request now, as while a sign-in provider or a store of its own cannot be reached"; every other problem of the API is `about:blank`, "and its status says it all"; its `504` says that a device did not answer in time; a `503` of the rates "may give no `Retry-After`" (`protocols/app/README.md`, API and Its OAuth endpoints);
  - the cloud link's token endpoint answers `503` `temporarily_unavailable` while "a store that it needs cannot be reached", and may give no `Retry-After`; the device answers a control channel's `429`, `503` or any other refusal with its backoff (`protocols/cloud/README.md`, Getting a token and The control channel).
- **What the driver and the pool raise** (asyncpg 0.32, SQLAlchemy 2.1.6, read in their sources 2026-12-26): asyncpg raises `OSError` for a connection refused or a name not found, and the built-in `TimeoutError`, itself an `OSError`, for `connect_timeout` and `command_timeout`, which SQLAlchemy passes on as they are; the pool raises its own `TimeoutError` when no connection is free within `pool_timeout`; PostgreSQL's own errors carry their SQLSTATE. A Drop In's wait, inside its deadline's `asyncio.timeout_at`, read a statement's `TimeoutError` as the device's deadline, and answered `504`.
- **What prior art reads as a database that cannot serve now** (read 2026-12-26): HikariCP drops a connection on SQLSTATE class `08` and on `57P01`, `57P02` and `57P03` (`ProxyConnection.java`, dev a4d93f4, lines 71 to 78 and 162); Spring reads classes `08`, `53`, `54`, `57` and `58` as a resource that failed, and `57014` as a statement cancelled (`SQLStateSQLExceptionTranslator.java`, main e10abff, lines 72 to 78 and 222); Google's APIs answer `UNAVAILABLE`, "a transient condition, which can be corrected by retrying with a backoff", with `503`, and `DEADLINE_EXCEEDED` with `504` (`google/rpc/code.proto`, lines 171 to 180). RFC 7009 has a client that gets `503` from a revocation endpoint assume that its token still stands (2.2.1).
- **Redis that serves as a replica** refuses each write with `READONLY` (`replica-read-only`, on by default), and once it has lost its primary with `replica-serve-stale-data` off, nearly every command that `READONLY` lets through with `MASTERDOWN`, which it checks after `READONLY` (Redis 8.12.2, `server.c`, `processCommand`; Redis's replication docs and `redis.conf`, read 2026-12-26), as after a failover that left the cloud on a replica. redis-py raises `ReadOnlyError` and `MasterDownError`, both `ResponseError`s (redis-py 8.2.1, `redis/exceptions.py` lines 93 and 261, `redis/_parsers/base.py` lines 156 and 164), which `shared/redis.py`'s `UNREACHABLE` did not count: every endpoint but the rates answered `500`.

## Decision

1. **PostgreSQL that cannot serve now is `DatabaseUnreachable`,** which each engine that `shared/database.py`'s `create_engine` makes raises from the driver's or the pool's own error, for every module and process:
   - **its pool, for a connection that it cannot give:** none opens, an `OSError`, the `connect_timeout` included; none is free within `pool_timeout`, the pool's `TimeoutError`; or PostgreSQL refuses it for now, by a SQLSTATE of class `08` (a connection that fails) or `53` (resources that run out, the connections included), or `57P01`, `57P02` or `57P03` (a server that shuts down, crashed, or starts or recovers);
   - **a transaction left waiting for its client,** past `idle_in_transaction_timeout`, 30 seconds, whose session PostgreSQL ends, `25P03`, and with it the locks it held (added 2026-12-31): the client froze, or its host was lost. The cloud itself waits up to 20 in one, for a second connection, then for Redis. GitLab ends its own after 60 (omnibus-gitlab, `postgresql/attributes/default.rb`, read 2026-12-31). A PgBouncer in front refuses the parameter at the start of a connection unless `ignore_startup_parameters` names it (its Configuration page, read 2026-12-31): the role then carries it, by `ALTER ROLE … SET`;
   - **a `handle_error` listener, for a statement that PostgreSQL could not serve:** its connection lost, as SQLAlchemy finds it, the `command_timeout`'s `TimeoutError`, or one of the same SQLSTATEs;
   - **not** a password refused, a database that does not exist, or a statement's own error, such as a constraint, a serialization failure or `57014`: those stay the driver's errors, which the server's handler answers `500` and logs, since waiting does not mend them; **nor** a task's cancellation, which SQLAlchemy counts as a lost connection, and which a caller's deadline reads; **nor** the pool's ping, whose failure SQLAlchemy reads itself, to open a connection in place of a lost one.
2. **Redis that serves as a replica counts as Redis that cannot be reached:** `ReadOnlyError` and `MasterDownError` join `UNREACHABLE`, with `ConnectionError`, `BusyLoadingError` among its subclasses, and `TimeoutError`.
3. **One handler answers them all,** `unavailable` in `shared/problems.py`, for `RatesUnavailable`, Redis's `UNREACHABLE` and PostgreSQL's `UNREACHABLE`, whatever the request met first:
   - **`503` with no `Retry-After`,** as ADR-0027 decided: nobody knows how long the outage lasts. Also for a statement with no answer within `command_timeout`: the app API's `504` says that a device did not answer, and OAuth's token endpoints have no `504`;
   - **`about:blank`** on the API, which names neither the store nor any value (SEC-5);
   - **`temporarily_unavailable`** at a route that `oauth.endpoint` marks: `/app/token`, `/app/revoke` and `/device/token`, which their modules mark, as Django marks a view with `csrf_exempt`, since `shared` names no module's paths. The handler reads the route from the request's scope, where Starlette's router puts it;
   - **the handshake's answer** at the control channel, which raises them on to the handler before it is open; once it is open, its session lets nothing of a store escape (`devices.service.links`).
   No route catches them itself.
4. **Logged by the engines, not for each request:** the pool warns as it stops giving connections, and each time the cause changes, with the error and its cause, its SQLSTATE or its type, and says when it gives one again, as ADR-0027's rates do of Redis; a statement that PostgreSQL could not serve is warned of each time, with the error, since each is a statement of its own. None names a value: the statement's values and PostgreSQL's DETAIL stay out of its errors already.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Catch the errors in each route, as the two token endpoints caught Redis's | Every route of every module, today's and the next, would need it, and one that forgets answers `500`. |
| `504` for a statement with no answer in time, as Google's `DEADLINE_EXCEEDED` | The app API's `504` says that a device did not answer, and an OAuth endpoint has no `504`: the app and the devices would read the wrong cause. |
| Every `DBAPIError`, or every `OperationalError`, as Django's code often catches | A password refused or a database missing would answer `503` for ever, read as an outage that passes; HikariCP and Spring choose by SQLSTATE. |
| Starlette middleware that catches the errors | It runs outside the router, so it cannot tell an OAuth endpoint; an exception handler is Starlette's own way, and the handler for `Exception` already answers `500`. |
| The OAuth endpoints' paths, listed in `shared/problems.py` | `shared` imports no module (import-linter), and a path listed far from its route is one that a new endpoint forgets. |
| A `Retry-After` from a setting | A guess stated as a fact, as ADR-0027 found. |

## Consequences

- Positive: one answer for one cause at every endpoint, which the app and the devices already handle; the control channel's devices back off as for Redis; an outage is one warning in the logs, not an error a request; a Drop In's wait no longer reads a slow statement as the device's silence.
- Negative / accepted trade-offs:
  - work done before the outage met the request stays done: a sign-in whose nonce Redis took, then whose account PostgreSQL could not keep, needs a new nonce;
  - a `53` class error, such as a disk full, answers `503` too, though only an operator mends it: it is warned of with its SQLSTATE each time;
  - a statement that runs past `command_timeout` under load answers `503`, and is warned of each time.
- Follow-up: none.

## References

- ai-platform c4776de: `protocols/app/README.md` (API, Its OAuth endpoints), `protocols/cloud/README.md` (Getting a token, The control channel).
- RFC 6749, 4.1.2.1 and 5.2; RFC 7009, 2.2.1; RFC 9110, 10.2.3 and 15.6.4.
- PostgreSQL 18, Appendix A, PostgreSQL Error Codes (`errcodes.txt`, REL_18_STABLE e2b196d).
- HikariCP `ProxyConnection.java` (dev a4d93f4); Spring Framework `SQLStateSQLExceptionTranslator.java` (main e10abff); `google/rpc/code.proto`.
- SQLAlchemy 2.1.6: `ConnectionEvents.handle_error`/`DialectEvents.handle_error`, `ExceptionContext.is_pre_ping`; asyncpg 0.32.
- Redis 8.12.2 `src/server.c` (`MASTERDOWN`, `READONLY`); redis-py 8.2.1 `redis/exceptions.py`.
- ADR-0012, decision 3; ADR-0027.

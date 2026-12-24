# 0024 — The api's WebSocket protocol held to the releases read, and a handshake that websockets refuses answered once

- **Status:** Accepted, 2026-12-24: technical decisions delegated to the assistant by the coordinator's brief on taking uvicorn past 0.54.0, which the coordinator checks in the pull request's review.
- **Date:** 2026-12-24
- **Amends:** [ADR-0012](0012-what-one-device-can-exhaust.md): decision 1's protocol parses no further a handshake that websockets cannot parse once uvicorn has answered it; decision 5's finish of a refusal goes, as the follow-up said once a release had uvicorn's pull request 3138; and the protocol, which its consequences left to its tests, is held by a test to the releases of uvicorn and websockets that were read, as [ADR-0019](0019-what-a-request-may-bring.md) holds the HTTP protocol.

## Context

- **ADR-0019's `WRITTEN_AGAINST`** (`tests/entry/test_http.py`) failed on uvicorn 0.58.0, the latest release, naming what to read again. Releases 0.55.0 to 0.58.0 change, for the api (the releases' notes and the source between the tags 0.54.0 and 0.58.0, github.com/Kludex/uvicorn, read 2026-12-24):
  - **0.55.0,** in the WebSocket protocol on websockets' sans-I/O, the api's: a denial's `websocket.http.response.start` marks the handshake complete (pull request 3138), which the cloud's protocol had done itself; and `data_received` answers a request that websockets cannot parse, with websockets' 414 or 431 or else a 400, then closes the connection (3236). 0.54 answered nothing and held the connection open. A connection lost or shut down tells a denied handshake from an accepted one by its denial, no longer by the handshake's completion.
  - **0.55.0,** in the HTTP protocol on httptools: the protocol hands the transport to the WebSocket protocol before it feeds it what came (3194); a field's value loses its trailing whitespace (3214); access logs name the target as it came (3195). `data_received`, which `HttpProtocol` copies, and `flow_control.py` did not change.
  - **0.56.0 and 0.57.0** add a connection's maximum age (`limit_connection_max_age`, 3275) and a lame duck that keeps serving at shutdown while clients move to new connections (`timeout_lame_duck`, 3283). Both are off by default (`config.py`), and `Server.shutdown` then runs as in 0.54.
  - **0.58.0** prefers zttp and zuvloop where `http` and `loop` are `auto` (3285, 3286). The api names its protocols, and neither package is installed.
- **websockets 17.4** refuses a request line or a field longer than 8192 bytes, or more than 128 fields (`MAX_LINE_LENGTH`, `MAX_NUM_HEADERS`, `http11.py`), and its server sets `handshake_exc` (`server.py`, read 2026-12-24). Its documentation names `handshake_exc`; `parser_exc` and `close_sent`, which the protocol reads too, are named only in its source's comments.
- **The cloud's protocol feeds a read to uvicorn 1 KiB at a time** (ADR-0012, decision 1). With 0.58.0, uvicorn answers in `data_received` whenever `handshake_exc` is set and no handshake has started, so the protocol ran that answer again for each piece after the refusal: 4 times for a field of 12000 bytes, and up to 8 in the api's head of 16 KiB (`max_request_head`). Only the first reached the peer, a 431; the rest went to a transport already closed, which uvloop drops without a word and asyncio warns of from the fifth write (a probe of the api as configured, 2026-12-24). A field of 20000 bytes never reaches websockets: `HttpProtocol` answers 431 first (ADR-0019).
- **The tests of the WebSocket protocol caught none of it:** the tests of `entry/websocket.py` passed on 0.58.0 before any change. ADR-0012 counted on them to fail if an upgrade changed what the protocol builds on; they fail only along the paths that they take.

## Decision

1. **The WebSocket protocol is held to the releases read.** `WRITTEN_AGAINST` in `tests/entry/test_websocket.py` names uvicorn 0.58.0 and websockets 17.4, and what was read of each: uvicorn's `websockets_sansio_impl.py` against `WebSocketProtocol`; websockets' `protocol.py`, `server.py` and `http11.py`, for an event for each frame, a Pong for each Ping, `fail`, the handshake's limits, and `parser_exc`, `handshake_exc` and `close_sent`. A test fails on any other version of either, naming what to read again, as ADR-0019's does for the HTTP protocol.
2. **Nothing more of what came is parsed once websockets cannot parse the handshake,** as once the peer breaks the link's rules or WebSocket's: the protocol stops feeding pieces once `handshake_exc` is set and drops the rest, so uvicorn answers once and closes once. A test sends a field and a target of twice websockets' line limit and counts one response, 431 or 414, and one close; another, against the api's server as configured, sends a field in a head that the api takes whole and counts one response and no warning.
3. **The protocol's finish of a refusal goes.** uvicorn 0.55.0 marks a refused handshake complete from the refusal's start (pull request 3138), so the protocol's own `send`, which did so, is removed, as ADR-0012's follow-up said.
4. **Neither a connection's maximum age nor the lame duck is set.** The api runs one replica behind the tunnel, and at shutdown it asks each device to connect again first (`ApiServer`, ADR-0011), which the cloud link names; a device that connects again while the replica stops finds none to take it either way.
5. **uvicorn's lock moves to 0.58.0,** and `pyproject.toml` asks for 0.58 at least, the release read. httptools stays 0.9.0, and websockets 17.4.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Rely on the tests of the WebSocket protocol alone, as ADR-0012 did | They passed on 0.58.0 while it ran a refused handshake's answer up to 8 times; a test catches only the paths that it takes, and a release adds paths. |
| Let uvicorn answer as it will, and feed a refused handshake on | Each piece after the refusal runs the answer again, into a transport already closed: how a read is cut decides how often, and asyncio warns from the fifth write. |
| Feed the whole read at once while the handshake lasts | Decision 1 of ADR-0012 feeds pieces so that it parses no further than the application takes; one rule for every state keeps it one path. |
| Set `timeout_lame_duck` or `limit_connection_max_age` | With one replica there is no other to move to, and the cloud link's `reconnect` already tells each device; a maximum age would cut sessions that the cloud link keeps open. |
| Hold websockets only through the lock | A renewal of the lock passes CI if no test takes a changed path, which is how 0.58.0 passed. |

## Consequences

- Positive: a refused handshake writes one response and closes once, however its bytes come. A renewal of uvicorn or websockets, Dependabot's or not, fails a test until someone reads what the protocol builds on and moves `WRITTEN_AGAINST`.
- Negative / accepted trade-offs: each renewal of either takes that reading, by hand, before its pull request can pass. The protocol still reads `parser_exc` and `close_sent`, which websockets does not document.
- Follow-up: uvicorn's `--timeout-write` (pull request 3230), which would replace ADR-0012's decision 2, was still open on 2026-12-24.

## References

- uvicorn 0.54.0 to 0.58.0: the tags' source, `uvicorn/protocols/websockets/websockets_sansio_impl.py`, `uvicorn/protocols/http/httptools_impl.py`, `uvicorn/protocols/http/flow_control.py`, `uvicorn/server.py`, `uvicorn/config.py`; the releases' notes, github.com/Kludex/uvicorn/releases; pull requests 3138, 3194, 3195, 3214, 3236, 3275, 3283, 3285, 3286 and 3230 (read 2026-12-24).
- websockets 17.4: `src/websockets/http11.py`, `server.py`, `protocol.py`; websockets.readthedocs.io, "Sans-I/O" API reference (read 2026-12-24).

# 0019 — What a request may bring: its head bounded in the api's own HTTP protocol, its body in the app

- **Status:** Accepted, 2026-12-23: technical decisions delegated to the assistant by the coordinator's brief on the request limits that the review of ai-cloud#56 asked for, as the prior art below agrees; the coordinator checks them in the pull request's review.
- **Date:** 2026-12-23
- **Revised:** 2026-12-24, for uvicorn 0.58: the protocol builds on uvicorn 0.58.0's own, not 0.54's, read again: `data_received`, which it copies, its callbacks, its cycles and `flow_control.py` did not change in what the protocol bounds; a field's value now loses its trailing whitespace after the protocol has counted it (pull request 3214). httptools stays 0.9.0, and `WRITTEN_AGAINST` names 0.58.0.

## Context

- **The review of ai-cloud#56** found that the api takes a request header of 10 MB, on every route.
- **uvicorn 0.54.0 bounds no part of a head** in the protocol that it runs on httptools, the api's (`httptools_impl.py`, read 2026-12-23):
  - `on_url` appends each piece of the target to what it holds, and `on_header` each field, a chunked body's trailers included, to the request's `headers`;
  - httptools 0.9.0, on llhttp, holds a field until it ends, before uvicorn sees it (tried 2026-12-23);
  - h11's `max_incomplete_event_size`, 16 KiB by default, bounds only uvicorn's other protocol, h11's, and it answers 400 over it, as for any request that it cannot parse (`h11_impl.py`). uvicorn's settings name no such limit for httptools (uvicorn.dev/settings, read 2026-12-23).
- **The app cannot bound a head:** the server holds it whole before the app runs.
- **The proxy in front,** cloudflared on `edge` ([ADR-0018](0018-deployment-hardening.md)), carries Cloudflare's limits: a URL of 16 KB, and request headers of 128 KB in all (Cloudflare's docs, read 2026-12-23). The api is also reached without it: in the tests, on a local network, and by its container's check.
- **The body is bounded already,** in the app: the app API fixes 64 KiB for every endpoint's body, with 413 (`shared/limits.py`), and the cloud link 1 MiB for a control channel's message (`ws_max_size`). A value that a protocol fixes lives once in code (AGENTS.md).
- **What the standards ask** (read 2026-12-23):
  - RFC 9112, 3: "A server that receives a request-target longer than any URI it wishes to parse MUST respond with a 414 (URI Too Long) status code", and every recipient should take request lines of 8,000 octets at least;
  - RFC 6585, 5: 431 (Request Header Fields Too Large) for fields too large, in all or one of them;
  - RFC 9112, 9.3.2: a server answers pipelined requests in the order they came;
  - RFC 9110, 6.5: a chunked body's trailer section holds fields as a head does.
- **What servers bound** (read 2026-12-23):

| Server | Request line or target | Head | Fields |
|---|---|---|---|
| Kestrel (`KestrelServerLimits`) | 8,192 | 32,768 | 100 |
| nginx (`large_client_header_buffers 4 8k`, `max_headers`) | 8k, with 414 | each field within 8k, with 400 | 1,000, with 400, since 1.29.8 |
| Apache 2.4 (`LimitRequestLine`, `LimitRequestFieldSize`, `LimitRequestFields`) | 8,190 | each field within 8,190 | 100 |
| Node.js (`--max-http-header-size`) | within the head | 16 KiB, 8 KiB before v13.13.0 | |
| Go (`DefaultMaxHeaderBytes`, go1.27.5) | within the head | 1 MiB | |
| h11 0.16 (`max_incomplete_event_size`) | within the head | 16 KiB, with a hint of 431 | |

## Decision

1. **The api's server bounds a request's head, in an HTTP protocol of the api's own:** uvicorn's on httptools, subclassed (`entry/http.py`), which `server_config` gives uvicorn as its `http`. Three settings, in `[api]`:
   - `max_request_target`, 8,192 bytes, with 414: as Kestrel, nginx and Apache bound the request line, above RFC 9112's 8,000;
   - `max_request_head`, 16,384 bytes from the request line to the blank line after the fields, with 431: as Node.js and h11 bound a head. The longest field that the api reads, a bearer token, has 8 KiB at most (the app API's `schema.json`);
   - `max_request_fields`, 100 header and trailer fields, with 431: as Kestrel and Apache allow.

   A target holds less than a head, which the settings check: a longer one would pass the head's limit first.
2. **The protocol counts to the byte** where each head ends: it feeds the parser a piece at a time, each no larger than what the head may still hold, cut after the first blank line and at a body's declared length. A chunked body's framing after its content and its trailer section are bounded by the same `max_request_head`, counted by the piece; what follows a chunked body's end in a piece is counted from the piece's last blank line, which ends a head, or a chunked body. So it may refuse a request early, by chunk framing that came in one read with content, or by content that came in one read after a chunked body's end, never late.
3. **A refusal is a problem** (RFC 9457), as the app's errors are, whose detail names the limit, with `connection: close`. It is answered once the requests before it are, in order; when the refused request's own answer has begun, the connection closes with no other. The connection reads nothing more from the refusal on. A request that the parser cannot parse keeps uvicorn's 400.
4. **Each refusal logs a fixed line,** which names no value, on `uvicorn.error` at `WARNING`, which the access log's setting drops with the other lines written for each request ([ADR-0012](0012-what-one-device-can-exhaust.md)).
5. **The body stays bounded in the app,** at the app API's 64 KiB, and a control channel's messages at the cloud link's 1 MiB. The proxy's limits are a second line, never the only one.

## Alternatives considered

| Alternative | Why not |
|---|---|
| uvicorn's h11 protocol, with `h11_max_incomplete_event_size` | It bounds the bytes held of one event only: neither the target apart nor the fields' count. uvicorn answers 400 over it, not 414 or 431, and h11 parses in pure Python where httptools runs llhttp |
| The limits in an ASGI middleware | The server holds the whole head before the app runs |
| The proxy's limits alone | 16 KB and 128 KB, and the api is reached without the proxy |
| A limit on each field, as nginx and Apache | The head's limit bounds each field in it; a second setting would buy nothing that the api reads |
| 400 for too many fields, as nginx answers | RFC 6585's 431 names what went wrong |
| Bodies bounded in the server too | The app API fixes them for every endpoint, in the app, which answers them as problems already |
| Reading on after a refusal, and dropping what comes | It costs the bandwidth of a client that keeps sending; the parser can take nothing after the refused request anyway |

## Consequences

- Positive:
  - a head of 10 MB is refused at 16 KiB, before uvicorn holds it, at every route and on every way in;
  - each limit is a setting, and each is tested at its edge, through the protocol and through the server.
- Negative / accepted trade-offs:
  - the protocol builds on uvicorn 0.54's own: its callbacks, its cycles, its queue of pipelined requests and its flow control, which a release of uvicorn may change, and on what httptools 0.9.0 takes. `uv.lock` pins both, each renewal is a pull request that CI tests ([ADR-0018](0018-deployment-hardening.md)), and a test fails on any other version of either, naming what to read again (`WRITTEN_AGAINST`, `tests/entry/test_http.py`);
  - a request may be refused early, by chunk framing that came in one read with content, or by content that came in one read after a chunked body's end;
  - a body that the app answers without reading is still parsed, and dropped, by uvicorn: bandwidth, not memory;
  - the connection closes at once after its answer, as uvicorn closes one after its 400: a client still sending may meet a reset before it reads the answer, which servers avoid by closing in stages (RFC 9112, 9.6);
  - the time that a head may take, which Kestrel bounds with `RequestHeadersTimeout`, 30 seconds by default, is not bounded here.
- Follow-up:
  - closing in stages, half first, for every answer that closes a connection, uvicorn's 400 included;
  - a bound on the time that a head takes.

## References

- The review of ai-cloud#56; the coordinator's brief on request limits, 2026-12-23.
- uvicorn 0.54.0, `protocols/http/httptools_impl.py`, `h11_impl.py`, `flow_control.py`; uvicorn.dev/settings; httptools 0.9.0, `parser.pyx`; h11 0.16.0, `_connection.py`, read 2026-12-23.
- RFC 9112, 3, 9.3.2 and 9.6; RFC 9110, 6.5; RFC 6585, 5; RFC 9457.
- `KestrelServerLimits`, learn.microsoft.com; nginx, `ngx_http_core_module` and `src/http/ngx_http_request.c`; Apache 2.4, `core` directives; Node.js, `--max-http-header-size`; Go go1.27.5, `net/http`; Cloudflare, "Connection limits", developers.cloudflare.com, 2026-12-23.
- `src/ai_cloud/entry/http.py`, `config/base.toml`, `tests/entry/test_http.py`.

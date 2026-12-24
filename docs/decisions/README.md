# Architecture decision records (ADRs)

Each significant decision is a short file: context, decision, alternatives considered and consequences — so that years from now we still know **why**.

- Template: [0000-template.md](0000-template.md). How to write one: the `adr` checklist (`.claude/skills/adr/SKILL.md`).
- Never rewrite an accepted ADR's text. A later change is recorded in a line of the ADR's header and named in its row below: a new ADR that supersedes it, wholly or in part (`Supersedes:` in the new one, `Superseded by` in the old one's status); a new ADR that amends it, adding to it or changing some of its details without replacing it, the two naming each other (`Amends:` and `Amended by:`), as ADR-0012 and ADR-0013 amend ADR-0011; or a dated item in its `Revised:` line, for a detail that changes with no new decision, such as a value that a protocol's new minor changes or a refinement accepted after a review, the text staying as it was. This repository marks only its own ADRs; how: the `adr` checklist, step 6.
- These are the cloud's own decisions. A decision that spans repositories, such as a protocol, is recorded in [ai-platform's decisions](https://github.com/trungnguyen278/ai-platform/tree/main/docs/decisions); cite it as "ai-platform ADR-NNNN".

| # | Decision | Status | Date |
|---|---|---|---|
| [0001](0001-architecture.md) | The architecture: a modular monolith, with ports and adapters | Accepted | 2026-10-28 |
| [0002](0002-stack.md) | The stack: Python, with LiveKit Agents | Accepted | 2026-10-28 |
| [0003](0003-conversation-pipeline.md) | The conversation pipeline: Gemini Live first, a chain of free tiers behind it | Accepted; amended by [ai-platform ADR-0026](https://github.com/trungnguyen278/ai-platform/blob/6319f69/docs/decisions/0026-voice-conversations-across-the-sides.md) (decisions 1 and 4) and [0017](0017-voice-models.md) (decisions 1 and 2) | 2026-10-28 |
| [0004](0004-hosting.md) | Hosting: one machine at home behind a tunnel, LiveKit Cloud for media | Accepted | 2026-10-28 |
| [0007](0007-media-at-home.md) | Media at home: devices at home talk through a LiveKit server at home | Proposed | 2026-10-29 |
| [0008](0008-data-and-tokens.md) | Data and tokens: SQLAlchemy Core on asyncpg, Alembic, Redis, and PyJWT | Accepted | 2026-11-01 |
| [0009](0009-domain-events.md) | Domain events: an outbox in each module, relayed by the worker to Redis Streams | Accepted; amended by 0022 | 2026-11-05 |
| [0010](0010-device-registrations.md) | Registering devices: challenges in PostgreSQL, used in the registration's transaction | Accepted; amended by [ai-platform ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md) (decision 1) | 2026-11-05 |
| [0011](0011-control-channels.md) | The devices' control channels: sessions in the replica that holds them, presence and hints in Redis, and checks against the registry | Accepted; revised for the cloud link 3.1, 3.2, 3.3, 3.10 and 3.11; amended by 0012 and 0013 (3.7) | 2026-11-11 |
| [0012](0012-what-one-device-can-exhaust.md) | What one device can exhaust: frames bounded below the session, connections cut once closed, handshakes counted once their token verifies, and reading bounded by length | Accepted; revised for the cloud link 3.11 and uvicorn 0.58; amended by 0024 | 2026-11-21 |
| [0013](0013-resuming-sessions.md) | Resuming a session: one record a device in Redis, written only by the connection that holds it | Accepted; revised for the cloud link 3.10 | 2026-11-24 |
| [0014](0014-updates.md) | Updates: the lowests in PostgreSQL, which an operator's command changes; the device's report kept with the device; releases, rollouts, announcements and the owner's requests in the same module | Accepted; decisions 10 to 13 superseded by 0015; revised for the cloud link 3.12 | 2026-12-01 |
| [0015](0015-update-notices-and-requests.md) | Update notices and requests: the channels' files read by each replica, and the owner's requests relayed over Redis to the session's replica | Accepted; decision 2's logs revised; amended by [ai-platform ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md) (decision 6) | 2026-12-03 |
| [0016](0016-sweeps.md) | The worker's sweeps: what is past its time, removed in every worker by batches that skip what a request holds | Accepted | 2026-12-22 |
| [0017](0017-voice-models.md) | The voice conversation's models: Gemini 4 Live first, a cascade of free tiers behind it, each turn's silence inferred | Accepted | 2026-12-23 |
| [0018](0018-deployment-hardening.md) | The deployment, hardened: read-only containers with file secrets, a worker's heartbeat, pinned images that Dependabot renews, and a CI job that upgrades over rows | Accepted; amended by 0023 (decision 6) | 2026-12-23 |
| [0019](0019-what-a-request-may-bring.md) | What a request may bring: its head bounded in the api's own HTTP protocol, its body in the app | Accepted; revised for uvicorn 0.58 | 2026-12-23 |
| [0020](0020-drop-in.md) | Drop In in the cloud: its own module, the service's switch in PostgreSQL, the device's setting in the registry | Accepted; amended by [ai-platform ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md) (decision 7) | 2026-12-23 |
| [0021](0021-livekit-rooms.md) | Drop In's rooms: one LiveKit room for each, made and closed by the cloud, a token for each participant, the device's join seen through the server API | Accepted; amended by 0022 | 2026-12-24 |
| [0022](0022-drop-in-records.md) | Drop In's ends from the accounts, and its records: each session's end told as an event, the records served to the home and swept after `drop_in_retention` | Accepted; amended by [ai-platform ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md) (decision 2) | 2026-12-24 |
| [0023](0023-one-uv.md) | One release of uv: the image's, which CI reads and a test holds the tests to | Accepted | 2026-12-24 |
| [0024](0024-websocket-protocol-releases.md) | The api's WebSocket protocol held to the releases read, and a handshake that websockets refuses answered once | Accepted | 2026-12-24 |
| [0025](0025-opening-set-up.md) | Opening set-up in the cloud: the device's `setup` in the registry as it last reported it, `setup.open` relayed as an update request | Accepted | 2026-12-25 |

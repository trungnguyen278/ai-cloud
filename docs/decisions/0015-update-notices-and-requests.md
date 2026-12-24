# 0015 — Update notices and requests: the channels' files read by each replica, and the owner's requests relayed over Redis to the session's replica

- **Status:** Accepted, 2026-12-03: a technical decision delegated to the assistant, accepted by the coordinator after the review of ai-cloud#39.
- **Date:** 2026-12-03
- **Supersedes:** [ADR-0014](0014-updates.md), decisions 10 to 13
- **Revised:** 2026-12-05, for ai-cloud#41, a technical change delegated to the assistant, accepted by the coordinator after its review: in decision 2, a replica logs again each time a channel's reading fails for another reason, not only as it starts to fail.
- **Amended by:** ai-platform's [ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md), 2026-12-25: with the app API 1.18, the owner and the members alike make the requests, so that in decision 6 `DevicesService.ask_update` checks that the person is of the home, where it checked their role.

## Context

- **What is decided already:**
  - ai-platform's [ADR-0017](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0017-update-channels.md) (f22953b): the channel files are a protocol of their own, the update channels 1.0, one file a channel, which a release's workflow publishes; **the device** chooses its release from its channel's file, and a release's phase is the file's `rollout_percent` against the device's own bucket; the cloud reads the files every `channel_check`, 600 s to start with, chooses for each connected device as the device does, and sends `update.notice` once a version a session, when it learns of it and after each `hello`, to a device that reports an older `available`, or none.
  - The cloud link 3.9: `update.notice`, then `update.install`, `update.cancel` and `update.configure`, which the device answers with `device.changed` that carries `reply_to` and its whole `update`, or with `error` `update_unavailable`, `update_in_progress`, `unknown_channel` or `not_supported`. A late answer still sets `update`.
  - The app API 1.11: `:installUpdate`, `:cancelUpdate` and `:configureUpdates`, for the owner and admins; `409` `device_not_connected` or `device_unsupported` without asking the device; the device's refusals as `409` of the same codes; `504` after `device_answer_timeout`, 10 s; and the device's `actions` and `notes` in what the app reads.
  - [ADR-0014](0014-updates.md) designed decisions 10 to 13 before the protocol existed: the worker reads the files and keeps their releases in PostgreSQL, the cloud runs staged rollouts with `ai-cloud release` and serves each device a file of its own, the updates announce, and the updates' routes relay the owner's requests. ADR-0017 put the phase in the file and the choice in the device: the cloud serves no file and runs no rollout.
  - [ADR-0011](0011-control-channels.md): a session lives in the replica that holds its connection, its presence in Redis names that connection, and the replicas hear each other through Redis's publish and subscribe. [The architecture](../architecture.md): replicas keep no state of their own, and Redis holds only what can be lost.
- **What is left open:** where the files are read and kept, how a request reaches the replica that holds the session and its answer comes back, which module holds the requests, and what the cloud answers when a device's answer is one that the app API does not name.

## Decision

1. **Each replica of the api reads the channels' files itself,** every `[updates] channel_check`, at once as it starts, from the address of each channel in `[updates.channels]`, and keeps the last file of each that it could read and took, in memory. Nothing is stored: a file is the publisher's, read again within `channel_check`, and a replica that starts reads it at once. The worker does not read them, for the notices are sent by the replicas that hold the sessions.
2. **A read is a device's** (the update channels, Reading the file): HTTPS only, the host's certificate verified, redirects followed by hand to `https` addresses only, at most 20, as Fetch fails a fetch whose "redirect count is 20"; a conditional `GET` with the `ETag` of the copy held, whose `304` keeps it, if the tag is one that can be sent back as it came (RFC 9110's `entity-tag`, 8.8.3, without its obs-text); no cookie, identifier or credential, the reads having a client of their own, whose jar keeps no cookie; the file as it is, without a content coding, so that its 4 MiB bound counts the bytes that arrive; within `[updates] channel_timeout`, its redirects included. A file is taken when it is JSON that every side can hold, passes the protocol's schema, and names the channel whose address it came from; otherwise the copy held stays. A replica logs when a channel's reading starts to fail and when it recovers, with the channel's name and the reason, which names neither the address nor a value. A channel that fails in a way that no check foresaw fails alone: its tag is dropped, in case it was the cause, and the others are read.
3. **`[updates.channels]` is a deployment's own,** in its `local.toml` as every address is (AGENTS.md): empty in `config/base.toml`, which then notices nothing and gives no notes. Each name is checked against the protocol's `$defs/code`, and each address against its `$defs/address`, as the settings load.
4. **The choice is the protocol's,** in the updates' domain (`updates/domain/channels.py`), run against `vectors/choosing.json`. The devices ask for it through their port `Releases`: `announced`, the version to notice, and `notes`, the address of the notes of the version that a device reports as `available`, the first listed release of its precedence, as the choice takes the first listed.
5. **A session notices** after the cloud's `hello`, the texts that it sends again and any `conversation.end`, and at each check, every `check_interval`, so a version learned reaches a connected device within `channel_check` and `check_interval`. It notices only in a session of 3.9 or later, from a device whose `hello` carries `update` with a `channel`. The versions noticed go with the session's record in Redis, in the field `noticed`, up to 128, the most releases that a file holds, so a resumed session does not notice again; a record written before 3.9 has none.
6. **The requests are the devices',** not the updates': the role's check, the device in its home, the session and the device's answer are all the devices' (ADR-0014's decision 13 put them in the updates). `DevicesService.ask_update` checks the role, then answers `device_unsupported` for a device whose latest `hello` is below 3.9 or carries no `update`, before `device_not_connected` for one whose presence names no connection: the first holds whether or not the device is connected, as its `actions` says.
7. **A request reaches the session's replica over Redis's publish and subscribe,** as Socket.IO's Redis adapter sends its requests between servers: every replica listens on `devices:requests`, and each on `devices:answers:<its identifier>` for the answers to its own. The request names its identifier, the device, the connection that the presence names, the replica that asked, and the request's fields. The replica that holds that connection sends it in the session, numbered, and keeps its number until `device_answer_timeout` passes; it answers at once `not_connected` before the cloud's `hello` and once the session ends or pauses, and `unsupported` in a session that takes none. The replica that asked waits `[devices] device_answer_timeout`, then answers `504`, as Socket.IO's adapter stops waiting after its `requestsTimeout`. What a replica cannot read there, it skips, as a hint.
8. **The device's answer:** a `device.changed` that carries `reply_to` is kept as any report, then answers the request, `200` with the device as the registry now holds it, or `502` if its report could not be kept; an `error` that carries `reply_to` answers with its code, `not_supported` as `device_unsupported`, and any code that the app API does not name as `502` `about:blank`, a bad answer from upstream (RFC 9110, §15.6.3). An answer to a request whose asker stopped waiting still sets the device's `update`. A request asked again after the session resumed on another connection waits for its answer there, where the older connection's numbers are not known: it gets `504`, and the app reads the device again, as the app API says.

## Alternatives considered

| Alternative | Why not |
|---|---|
| ADR-0014's decision 10: the worker reads the files, and keeps their releases in PostgreSQL | The file is the publisher's truth and the device reads it too: a stored copy is a second truth, and the replicas that notice would have to read the store each check. Reading costs one conditional request a channel every 600 s a replica. |
| ADR-0014's decision 11: staged rollouts run by the cloud | ADR-0017 puts the phase in the file, against the device's own bucket: the device chooses, and a cloud that served files of its own would be a second publisher. |
| A stream, or a list a device, for the requests | A request matters only while its asker waits, 10 s: publish and subscribe carries it to the replicas listening at the time, which is all that it needs, and leaves nothing to clean up. |
| The request sent only to the replica that holds the session | The presence names a connection, not a replica: every replica hears the request, and only the one that holds the connection sends it, as hints reach every replica. |
| One channel for every answer | Every replica would read every answer: an answer goes to the channel of the replica that asked, as the adapter's `publishOnSpecificResponseChannel`. |
| `device_not_connected` before `device_unsupported` | A device that takes no request would be shown as one that will take it once connected; its `actions` already say that it takes none. |
| `500` for a device's error that the app API does not name | The cloud did not fail: the device, upstream, answered with what the cloud cannot pass on. |

## Consequences

- Positive:
  - a release reaches every connected device of 3.9 within `channel_check` and `check_interval`, from any replica, without a store or a migration;
  - the app's requests reach the device on whichever replica holds it, and the app gets the device's own answer, or a timeout after `device_answer_timeout`;
  - the cloud and the device choose alike, from the same file and the same vectors.
- Negative / accepted trade-offs:
  - each replica reads each file; with N replicas, N conditional requests every `channel_check`;
  - two replicas can hold different files of a channel for up to `channel_check`, so meanwhile a device's notice, and the notes that the app is given, can depend on the replica;
  - a replica that starts while a publisher is down has no file until it can read one: no notice and no notes, while the devices still read their files themselves;
  - a request whose answer is lost on Redis, or that is asked as the session moves to another connection, gets `504`, and the app reads the device again;
  - the notices wait for a deployment to name its channels' addresses.
- Follow-up:
  - an operator's view of what each replica read last, should one be needed.

## References

Retrieved 2026-12-03:

- ai-platform f22953b: [ADR-0017](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0017-update-channels.md), decisions 2, 4 and 5; the cloud link 3.9 ([Update notices](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/cloud/README.md#update-notices), [Update requests](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/cloud/README.md#update-requests)); the app API 1.11 ([Updating a device](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/app/README.md#updating-a-device)); the update channels 1.0 ([Reading the file](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/updates/README.md#reading-the-file)); `vectors/choosing.json`.
- Socket.IO's Redis adapter, [`lib/index.ts`](https://github.com/socketio/socket.io-redis-adapter/blob/main/lib/index.ts) and [README](https://github.com/socketio/socket.io-redis-adapter#options): `requestChannel`, `responseChannel`, `publishOnSpecificResponseChannel`, and `requestsTimeout`, 5,000 ms by default.
- [Fetch](https://fetch.spec.whatwg.org/#http-redirect-fetch), HTTP-redirect fetch: "If request's redirect count is 20, then return a network error."
- [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110), §13.1.2 (If-None-Match), §15.4.5 (304 Not Modified), §15.6.3 (502 Bad Gateway), §15.6.5 (504 Gateway Timeout).
- [Redis Pub/sub](https://redis.io/docs/latest/develop/pubsub/#delivery-semantics), Delivery semantics: "Redis' Pub/Sub exhibits _at-most-once_ message delivery semantics."

# 0025 — Opening set-up in the cloud: the device's `setup` in the registry as it last reported it, `setup.open` relayed as an update request

- **Status:** Accepted, 2026-12-25: technical decisions delegated to the assistant by the coordinator's brief on the app API 1.19 and the cloud link 3.16, within ai-platform's [ADR-0029](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0029-opening-set-up-again.md), which decides what each side does.
- **Date:** 2026-12-25
- **Amended by:** [ADR-0026](0026-setup-in-an-older-session.md): in decision 1, a `hello` that resumes a session of 3.15 leaves no `setup` in the registry, since nothing in that session can update it.
- **Amended by:** ai-platform's [ADR-0034](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0034-limits-on-relayed-requests.md), decision 3, 2026-12-25: with the app API 1.22, decision 3's request has a limit, the requests relayed to a device: it counts against `relay_rate`, for the account, and `device_relay_rate`, for the device, whose most bounds the set-up codes that someone in its radio range can try (SEC-16); past either it gets `429` with `Retry-After`, before the device is asked. It still has no `Idempotency-Key`.

## Context

- **ai-platform's ADR-0029** (Accepted, 2026-12-24), decision 2: the home's owner or one of its members asks a device from the app to open set-up, so that it can be given another network, as Matter's administrator opens a commissioning window. The cloud relays the app API's `:openSetup` on the cloud link as `setup.open`, "as it relays an update request". The device reports `setup`, `open` or not, in its `hello` and, whenever set-up opens or closes, in a `device.changed`. Requests are limited in number only by the app API's own limits, as Matter limits none.
- **The cloud link 3.16** (Opening set-up, ai-platform de9ed05, read 2026-12-25): a cloud of before ignores `setup` in a `hello`; a device sends it in a `device.changed` only in a session of 3.16 or later; the cloud sends `setup.open` "only in a session of 3.16 or later, to a device whose latest `hello` carries `setup`"; a device that does not open set-up on request answers `error` `not_supported`; a late answer or a lost connection does what it does to an update request. A resuming `hello` gives `setup` as it is now.
- **The app API 1.19** (Opening set-up; Reading a home's devices: `setup`): `setup` comes "from a device whose latest `hello` is of the cloud link 3.16 or later and carries `setup`", with `open` "as it last reported it", and the app shows it only while the device is `connected`. `:openSetup` has no body and no `Idempotency-Key`, answers `200` with the device, and refuses in this order: the roles', `device_unsupported` (the device does not open set-up on request, which the cloud answers without asking it, or it answers `not_supported`), `device_not_connected`, then `504` or `502` as for an update request.
- **The cloud already keeps what a device reports** in its registry row, written by the session as it reads a `hello` (`describe`) or a `device.changed` (`report`): its updates, its Drop In setting and its allowed classes ([ADR-0020](0020-drop-in.md), decision 4). It relays the update requests and `drop_in.configure` through [ADR-0015](0015-update-notices-and-requests.md)'s relay, as one kind, `DeviceRequest`, which names the part of `device.changed` that answers it ([ADR-0020](0020-drop-in.md), decision 6).

## Decision

1. **The registry keeps whether set-up is open on each device,** in one nullable column, `devices.setup_open` (`devices_0010`), which the session writes as it writes the other parts that a device reports. Each `hello` sets it, and clears it when the `hello` lacks `setup`, read by the `hello`'s own minor, as `drop_in` is; a `device.changed` sets it only in a session of 3.16 or later. A connection's end leaves it as it was: the app API gives it as the device last reported it, and the app hides it while the device is not connected, since one that lost its network may have opened set-up with no session to report it in. Opening set-up changes no device's version, so no `etag`, as its updates and its Drop In do not.
2. **`setup.open` is one more `DeviceRequest`,** which `setup` answers and `not_supported` refuses, relayed by ADR-0015's relay to whichever replica holds the session. The devices service checks the roles, then whether the device opens set-up on request (`link.opens_setup`: a latest `hello` of 3.16 or later that carries `setup`), then the presence, then asks, in the app API's order; a session takes the request only in a session of 3.16 or later whose latest `hello` carries `setup`, and answers `unsupported` otherwise, as for a session of 3.15 that a `hello` of 3.16 resumes. The three requests that the app relays share one step, `_relay`, which finds the connection and asks; each maps its own replies.
3. **No limit of its own,** and no `Idempotency-Key`: the app API names neither, and ADR-0029 counts on the person's session, the app API's limits and the radio range. A request repeated while set-up is open gets the same answer from the device.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Keep `setup` with the session, in Redis, beside its record | It would go with the session, while the app API gives it as the device last reported it; and the registry already keeps every other part that a device reports, through one path written in one transaction. |
| Clear `setup` when the connection ends | The cloud does not know what the device does then: one that lost its network opens set-up by itself. The app hides `setup` while the device is not connected, which the cloud link and the app API both say. |
| Answer `:openSetup` from the registry, without asking, once `setup` says open | The device keeps its code and its window and answers the same, so asking costs one message; the registry may be out of date, as after a lost `device.changed`, and only the device's answer is what the app API asks for. |
| A request type and relay of its own for set-up | It would repeat ADR-0015's relay, whose timeout, late answers and lost connections the cloud link asks for as they are. |

## Consequences

- Positive: a device of 3.16 reports and opens set-up through the paths that its updates and its Drop In already take, on whichever replica holds its session; the app sees `setup` in every read of the device, and nothing else of a device changes.
- Negative / accepted trade-offs: `setup` may say open while set-up has closed on a device that lost its connection before it could report it; its next `hello` corrects it, and the app shows it only while the device is connected.
- Follow-up: none.

## References

- ai-platform's [ADR-0029](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0029-opening-set-up-again.md), decision 2; `protocols/cloud/README.md`, Opening set-up, `device.changed`, Errors; `protocols/app/README.md`, Opening set-up, Reading a home's devices, Problems, Limits; `examples/setup-open.json` of each (ai-platform de9ed05, read 2026-12-25).
- [ADR-0015](0015-update-notices-and-requests.md), the relay; [ADR-0020](0020-drop-in.md), decisions 4 and 6.

# 0028 — Held devices in the cloud: the registration's `jti` kept as a hash on the device's row, the hold judged last at the token endpoint

- **Status:** Accepted, 2026-12-25: technical decisions delegated to the assistant by the coordinator's brief on the cloud link 3.17 and the app API 1.21, within ai-platform's [ADR-0032](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0032-a-device-that-lost-its-data-set-up-again.md).
- **Date:** 2026-12-25

## Context

- **ai-platform's ADR-0032:** a device that lost its data keeps its key, and its home still holds it, so anyone who gave it a network could connect it there. The cloud holds such a device, and gives it no token, until a person of its home sets it up again or confirms it.
- **The cloud link 3.17, Held for its home** (ai-platform a65e7d4, read 2026-12-25). The cloud keeps:
  - the `jti` of the registration that bound the device, answered `200` or `201`;
  - whether the device has named it in an assertion that the cloud accepted.

  It accepts an assertion that names that `jti`, one without `registration` from a device that has never named it, and any assertion of a binding with no `jti` recorded. Any other assertion that passes every other check gets `400` `authorization_pending` (RFC 8628, §3.5), and the cloud keeps what it named. A set-up by a person of the home lifts the hold, and so does `:confirm`. The claim is part of the assertion, which neither side logs (SEC-5).
- **The app API 1.21, Confirming a held device:** a device's `held`, and `POST …/devices/{device_id}:confirm` for the owner and the members, with no body and no `Idempotency-Key`. It answers `200` with the device, also when the device is not held, and its only problems are the roles'. Its example, `held.json`, keeps the device's `etag` through the hold and the confirmation.
- **What the cloud already does:**
  - It keeps each challenge as its SHA-256 ([ADR-0010](0010-device-registrations.md)).
  - Its token endpoint checks the rate, the key, the assertion, `client_id` and the first use of the assertion's `jti`, in that order.
  - A registration of a device into its home again takes the home, then the challenge, then the device's row ([`ports`](../../src/ai_cloud/devices/ports/__init__.py), `Transaction`).

## Decision

1. **The device's row keeps its bond** (`devices_0012`), in four columns:
   - `registration_hash`: the SHA-256 of the binding registration's `jti`. It is null for a binding made before, and for a registration whose `jti` is not a non-empty string. Such a binding is never held.
   - `registration_named`.
   - `held`.
   - `held_registration_hash`: what the latest held assertion named, or null for none.

   Two CHECKs keep them coherent: nothing is named or held without a registration, and nothing is kept as named while the device is not held. A hold changes neither the version nor the ETag, as `held.json` shows.
2. **The rules are pure functions** of `domain/holds.py` (`asked`, `confirmed`, `bound`), over a frozen `Bond`. The service only reads, applies and writes it.
3. **The hold is judged last at the token endpoint,** in a transaction of its own:
   - after the rate, the key, the assertion's checks and its first use, since the cloud link holds only an assertion "which passes every other check";
   - with a lock on the device's row (`hold_device`), and a write only when the bond changes.

   An assertion whose `registration` is present but is not a non-empty string, `null` included, is `invalid_grant`, as for any claim that does not verify. A device removed meanwhile gets `invalid_client`.
4. **A registration answered `200` or `201`** keeps its `jti`'s hash, and treats the device as one that has not named it yet. So a device of 3.16 that is set up again passes its next request with no `registration`, as the cloud link's "lifts the hold, for the device's next request" asks.
5. **A confirmation** follows what the device's latest held assertion named:
   - If it named a `jti`, that `jti` becomes the binding, and the device counts as having named it. The device's next request names it anyway, and a request with none after it is held, as after any registration that the device has named.
   - If it named none, the binding stays, and the device counts as never having named it, as the cloud link says.

   A confirmation locks the device's row and nothing else, so it keeps the registration's order. It writes and logs only when the device is held. Repeated, it answers the same.
6. **A held device is refused nothing else.** Its connections and sessions are not checked for the hold:
   - the cloud link puts the hold at the token endpoint;
   - a held device gets no token;
   - a token issued before the hold lives at most `access_lifetime`.

   `connected` stays the registry's presence.
7. **Logs:** "a device is held for its home" when a device becomes held, and "a held device was confirmed", each with the home and the device only. They never carry the claim, nor its hash.

## Alternatives considered

| Option | Why not |
| --- | --- |
| A table of its own for the bindings | It would hold one row for each device, read with the device's row at every token request, and deleted with it: a join for nothing. |
| Keep the `jti` as it came | It is part of the assertion, which no side logs or keeps (SEC-5). A hash compares the same, as the challenges' does. |
| Judge the hold before the assertion's first use | The cloud link holds only an assertion that passes every other check. A replayed assertion would then mark the device held, from a request that the cloud refuses anyway. |
| Refuse a held device's connection or session too | The cloud link puts the hold at the token endpoint, and a held device has no token. A second check would repeat the first, on every message's path. |
| Give a hold a new version, and so a new ETag | The app API's example keeps the ETag, and `held` is the cloud's state, not the home's choice. A rename's `If-Match` would then fail on a change that nobody made. |
| Lock the home for a confirmation | Only the device's row changes. A registration takes the device's row last, so a confirmation that takes the row alone keeps the order. |

## Consequences

- **Positive:**
  - A device that lost its data serves no one until its home sets it up again or confirms it.
  - A token request costs one locked read of the device's row more, and a write only when the bond changes.
  - The app sees the hold in every read of the device.
- **Negative / accepted trade-offs:**
  - Two token requests of one device wait for each other at the device's row. That happens about once per `access_lifetime`.
  - A binding made before 3.17 stays unprotected until a person of its home sets the device up again, as the cloud link says.
- **Follow-up:** none.

## References

- ai-platform's [ADR-0032](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0032-a-device-that-lost-its-data-set-up-again.md).
- `protocols/cloud/README.md`: Held for its home, Tokens from the server, SEC-5.
- `protocols/app/README.md`: Confirming a held device, Reading a home's devices; `examples/held.json`.
- RFC 8628, §3.5; RFC 6749, §5.2.
- [ADR-0010](0010-device-registrations.md): the challenges kept as their SHA-256, and the keys that the token endpoint finds.

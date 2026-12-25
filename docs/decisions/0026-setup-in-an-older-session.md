# 0026 — A session of 3.15 that a `hello` of 3.16 resumes: the registry forgets the `hello`'s `setup`

- **Status:** Accepted, 2026-12-25: technical decisions delegated to the assistant by the coordinator's brief on the review of #81 and the app API 1.20.
- **Date:** 2026-12-25
- **Amends:** [ADR-0025](0025-opening-set-up.md), decision 1: a `hello` that resumes a session of 3.15 leaves no `setup` in the registry, where it was read by the `hello`'s own minor.
- **Revised:** 2026-12-25, for the review of #82, finding 2, its decisions unchanged:
  - the context's stale `open: true` has the app offer `:openSetup` wrongly, not going on with set-up: the app offers the request while `open` is false, and the session refuses it with `unsupported`, while going on with set-up is a Bluetooth LE run "with nothing more from the cloud" (the app API, Opening set-up);
  - the forget also hides an `open: true` that is still true at the resume, for example when set-up was opened on the device just before: while that window lasts, the app offers neither going on with set-up nor the request, and the person reads the code on the device's screen as for any device that does not open set-up on request;
  - the race of the consequences opens at the resuming connection's `describe`, before the lowests and the claim (`Links.establish`), not between the claim and the forget, with the same outcome;
  - the forget departs also from the cloud link, which lists `setup` among the fields of a resuming `hello` "which replace the session's as a `device.changed` does", and from its 3.12 rule that a `hello` counts by the version that it speaks; ai-platform's [#100](https://github.com/trungnguyen278/ai-platform/pull/100) settles it (a65e7d4, 2026-12-25: its ADR-0035, the cloud link 3.18 and the app API 1.23), which the cloud implements with the pin's move.
- **Amended by:** ai-platform's [ADR-0035](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0035-fields-a-resumed-session-cannot-carry.md), 2026-12-25, with the cloud link 3.18 and the app API 1.23: decision 1's forget of `setup` becomes one of every field that the session cannot carry: `Store.keep_session`, which replaces `Store.forget_setup`, keeps the version of the device's latest session, and drops `update` and the owner's kept update choices before 3.8, `drop_in` before 3.15 and `setup` before 3.16; the app API gives each field by that version, and the cloud ends such a session with `bye` `newer_version` once quiet, from the device's first `ping` on the resumed connection, so that its device opens a session of the newer version. The race of the consequences now reaches the session's version too: `keep_session` finds the row by its identifier and `create_time`, not by the session that holds it, so one of an older connection that lands after a newer one's leaves the older version, without the newer session's `drop_in` and `setup`, until the device's next `hello` (the review of #84, finding 2).

## Context

- **A resumed session keeps its version** (the cloud link, `hello`, `protocol`: "A resumed session keeps its version."; ai-platform de9ed05, read 2026-12-25). A device of 3.16 whose session a cloud of 3.15 began, before the cloud was upgraded, resumes it at 3.15 with a `hello` of 3.16, which carries `setup` as it is now.
- **In that session nothing can update `setup`:** "a device of 3.16 sends it in no `device.changed` of a session of 3.15" (the cloud link, 3.16), and the cloud sends `setup.open` "only in a session of 3.16 or later" (Opening set-up). The session refuses `setup.open` with `unsupported` (ADR-0025, decision 2), so `:openSetup` answers `409` `device_unsupported`.
- **ADR-0025 kept the `hello`'s `setup` all the same,** read by the `hello`'s own minor (decision 1). The review of #81 found it, finding 3: for the rest of that session, a connected device's `setup` can be stale, for example `open: true` after the window has closed, and the app offers to go on with set-up (the app API, Opening set-up) on a device that its own request then finds unsupported. It follows the letter of the app API 1.19, which gives `setup` "from a device whose latest `hello` is of the cloud link 3.16 or later and carries `setup`".

## Decision

1. **Once a `hello` that carries `setup` resumes a session of 3.15,** the session forgets the `setup` that `describe` wrote from it, in the registry row of the registration that it holds (`Store.forget_setup`), as a `hello` without `setup` leaves it. What the app sees then matches what the session can do: no `setup`, and `:openSetup` refused before the device is asked, as for any device that does not open set-up on request, until a session of 3.16 begins and its `hello` reports `setup` again.
2. **The `hello` is still described first,** by its own minor, as every other part of it is (ADR-0025, decision 1): the claim of the session, which says whether it resumes and at which minor, comes after `describe` in `Links.establish`, and a session that the claim does not resume, a new one of 3.16, keeps the `setup` as written.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Keep the `hello`'s `setup`, as ADR-0025 did | Nothing updates it for the rest of the session; the app shows a state that may be wrong and offers a request that the session refuses. |
| Read the resuming `hello` by the session's minor in `describe` | The claim that gives the session's minor comes after `describe`, which also writes the `hello`'s other parts; moving it would reorder how every session begins for this one field. |
| Refuse the resume, so that the device opens a session of 3.16 | A new session loses what the cloud sends again when one is resumed (Resuming a session), for a field that the app reads. |

## Consequences

- Positive: in a session that cannot carry `setup`, the app sees none and is offered nothing that the cloud then refuses.
- Negative / accepted trade-offs: it departs from the letter of the app API 1.19's "latest `hello` … of the cloud link 3.16 or later" in this one case, which needs a cloud upgraded while a session of 3.15 is parked. A newer connection of the same device whose `hello` lands between the claim and the forget loses its `setup` until its next `hello` or `device.changed`, as an older connection's last `device.changed` can already overwrite a newer `hello` (the review of #81).
- Follow-up: ai-platform may say it in the app API's `setup`. A session of 3.14 that a `hello` of 3.15 resumes keeps the `hello`'s `drop_in` the same way (#73), which the owner's Drop In choices bear on; it stays as it is.

## References

- ai-platform's `protocols/cloud/README.md`: 3.16, `hello` (`protocol`), Opening set-up, Resuming a session; `protocols/app/README.md`: Opening set-up, Reading a home's devices (ai-platform de9ed05, read 2026-12-25).
- [ADR-0025](0025-opening-set-up.md), decisions 1 and 2; [ADR-0013](0013-resuming-sessions.md).
- The review of #81, finding 3.

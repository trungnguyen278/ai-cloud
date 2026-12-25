# 0020 — Drop In in the cloud: its own module, the service's switch in PostgreSQL, the device's setting in the registry

- **Status:** Accepted, 2026-12-23: technical decisions delegated to the assistant by the coordinator's brief on Drop In, part A, within ai-platform's [ADR-0027](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0027-drop-in.md), which decides what each side does.
- **Date:** 2026-12-23
- **Amended by:**
  - ai-platform's [ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md), 2026-12-25: decision 7 no longer holds; with the app API 1.18, the owner and the members alike turn a device's Drop In on and off, and the devices module asks the accounts only whether a person is of the home (`People.in_home`).
  - ai-platform's [ADR-0035](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0035-fields-a-resumed-session-cannot-carry.md), 2026-12-25, with the cloud link 3.18 and the app API 1.23: the cloud gives back no Drop In setting, in a session of any version, so decision 4's `chosen_drop_in` is dropped (`devices_0011`) and decision 5's cloud reads and keeps each device's setting, but gives none back; the registry keeps the version of each device's latest session (`session_major`, `session_minor`), by which the app API gives `drop_in`, and holds no `drop_in` from a `hello` that resumes a session of before 3.15.

## Context

- **ai-platform's ADR-0027** (Accepted, 2026-12-23) gives the devices a Drop In, done as Alexa's: a person of the home with an account talks from the app through a device, with no one to accept.
  - Decision 2: the device holds its own setting, off at first, and reports it in `drop_in`; the cloud keeps the value that the device last reported without `default`, gives it back in its hello's `choices` to a device that names its own a default, and relays the owner's or an admin's change as `drop_in.configure` (the cloud link 3.15).
  - Decision 6: "ai-cloud's admin page holds" the service's switch, "and it starts off". While it is off, the cloud opens no Drop In and relays no `drop_in.configure`, and the app API leaves `drop_in` out of every device and refuses with `drop_in_unavailable`. Turning it off ends each live Drop In, `not_allowed`. "The devices never learn of it."
  - Decision 8.2: the app API's `drop_in`, `{on, allowed}`, while the switch is on, and `:configureDropIn`, "relayed as the update requests are" (the app API 1.17).
  - It leaves to ai-cloud where the cloud holds all this.
- **The work comes in two parts.** Part A, this one: the device's setting on the cloud link 3.15, the switch, and the app API's setting. Part B: a Drop In's room, its tokens and its ends, the app API's Drop Ins and their records, with `drop_in_retention`. The app API stays announced at 1.16 until B serves all of 1.17.
- **What ai-cloud has for operator state:** the lowests, in PostgreSQL, which `ai-cloud lowest` changes while the cloud runs, and which each replica reads at each decision ([ADR-0014](0014-updates.md)). It has no admin page and no admin API yet: the brief asks for neither.
- **Prior art for a command that opens and closes a service's feature:** Mastodon's `tootctl settings registrations open` and `close`, "Opens registrations" and "Closes registrations", one command each way, the state kept in the database (docs.joinmastodon.org/admin/tootctl, read 2026-12-23).

## Decision

1. **A module, `drop_ins`, owns Drop In in the cloud:** the switch now; B's Drop Ins, their records and their retention.
   - Its records outlive the device they name, and it shares nothing with the planned `conversation` module: a Drop In has no agent, no pipeline, no persona and no tools.
   - The layers are `entry`, then `updates | drop_ins`, then `devices`, `accounts` and `shared`, which an import contract keeps, with one more that keeps its insides its own.
   - `devices` reads the switch through its port `DropInSwitch`, which `entry` fills with `DropIns`, as it reads the lowests through `Lowests`.
   - The device's setting stays in `devices`, which holds the control channel and the registry.
2. **The switch is one row in PostgreSQL,** `drop_ins.switch`, whose `id` a check holds at 1.
   - No row is off, as the switch starts (`STARTS_ON`): a fresh database, and the tests' truncation, start safe.
   - Turning it is an upsert, logged with its new state.
   - Every replica reads it at each decision that needs it, and caches it past none. A device list reads it once, and only when one of its devices takes Drop Ins.
3. **An operator turns it with `ai-cloud drop-in show`, `on` or `off`,** which prints `{"on": …}` as JSON, after Mastodon's `tootctl settings registrations`, and as `ai-cloud lowest` prints the lowests.
   - The admin page's control, when it comes, calls the same service function, `DropIns.turn`.
   - Part B hooks into that function: turning the switch off ends each live Drop In, `not_allowed`, whichever control turned it, each time it is turned off, so that a second turn ends what the first missed.
4. **The registry keeps three columns on each device** (`devices_0009`):
   - `drop_in`, the setting as the device last reported it;
   - `chosen_drop_in`, the owner's, the last value that it reported without `default`;
   - `allowed_classes`, its safety classes as it last reported them, which the app's `allowed` reads (`privacy`): NULL for a device kept before, until its next hello.
   - Each goes with the device's row when it is removed, so a device registered again starts with none.
5. **The switch hides and refuses; it never touches the devices.** The cloud reads, keeps and gives back each device's setting whatever the switch, since the devices never learn of it.
6. **Requests to a device are one kind, `DeviceRequest`,** which names the part of `device.changed` that answers it: `update` for the update requests, `drop_in` for `drop_in.configure`.
   - An answer without that part is no answer the cloud can give back: the app gets 502.
   - A device that answers `not_supported` takes no Drop In: `drop_in_unavailable`, as the app API orders it.
7. **Roles:** `Access.OWN` names the home's owner, who alone turns a device's Drop In on; the owner or an admin turns it off.

## Alternatives considered

- **The switch in configuration,** a setting in `config/` or the environment: turning it would restart every replica, and replicas would disagree during a rollout. ADR-0027 has it turned while the service runs.
- **The switch in Redis:** a key lost with Redis's data would turn Drop In off unseen. The lowests, the other state that an operator turns, are in PostgreSQL.
- **A cache of the switch, with a lifetime:** a Drop In could open after the switch was turned off. Reading one row at each decision costs one indexed query.
- **The switch in `devices` or `updates`:** neither holds Drop In's records, which B adds, and which outlive a device.
- **Drop In in `conversation`:** a Drop In shares none of a conversation's pipeline.

## Consequences

- An operator turns Drop In on for the whole service with one command, and off again; every replica follows at its next decision.
- Part B adds the room, the tokens, the ends, the records and their retention to `drop_ins`, and the end of each live Drop In to `DropIns.turn(False)`.
- The admin page, when it comes, adds a control and calls `DropIns.turn`.
- The app API stays announced at 1.16 until B serves all of 1.17.

## References

- ai-platform's ADR-0027, decisions 2, 6 and 8.2; the cloud link 3.15 and the app API 1.17, at ai-platform 709425f.
- The coordinator's brief on Drop In, part A, 2026-12-23.
- Mastodon, `tootctl settings registrations`, docs.joinmastodon.org/admin/tootctl, read 2026-12-23.
- `src/ai_cloud/drop_ins/`, `src/ai_cloud/entry/drop_ins.py`, `src/ai_cloud/devices/domain/link.py`, `src/ai_cloud/devices/service/devices.py`.

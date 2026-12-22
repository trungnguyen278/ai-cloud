# 0014 — Updates: the lowests in PostgreSQL, which an operator's command changes; the device's report kept with the device; releases, rollouts, announcements and the owner's requests in the same module

- **Status:** Accepted, 2026-12-01: a technical decision delegated to the assistant, accepted by the coordinator after the review of ai-cloud#38. Decisions 10 to 13 superseded by [0015](0015-update-notices-and-requests.md), 2026-12-03: ai-platform's ADR-0017 put a release's phase in its channel's file and the choice in the device.
- **Date:** 2026-12-01, revised the same day after that review
- **Revised:** 2026-12-22, for the cloud link 3.12 ([ai-platform ADR-0023](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0023-a-device-that-lost-its-data.md)): the cloud keeps each device's owner's choices of its updates, its channel and its automatic updates, apart from the device's report, and gives one back only to a device that says that it holds none. Decision 13's "the cloud keeps no wish of its own beside the device's report" and the refused "owner's wishes kept in the cloud, as a desired state" hold otherwise: the cloud applies no choice, the device holds its own, and its report stays what the app shows.

## Context

- **What is decided already:**
  - [ADR-0001](0001-architecture.md) names `updates` among the cloud's modules, and [ADR-0011](0011-control-channels.md) left the device's version to it. [The architecture](../architecture.md): replicas keep no state, PostgreSQL holds the registry, and Redis only what can be lost.
  - ai-platform ADR-0016 (Accepted, 2026-12-01), the cloud link 3.8 and the app API 1.10 (ai-platform 1840855, tags `cloud/v3.8` and `app/v1.10`):
    - the cloud keeps a lowest version for each kind and model of device, and of the cloud link; it orders versions by SemVer 2.0.0's precedence, and a `software` that SemVer cannot read is below every lowest;
    - a major that it no longer speaks gets `410 Gone`, and a version or software below the lowest `bye` `update_required`; a raised lowest ends every session that the cloud would no longer open;
    - the device reports its updates in `update`, in its `hello` and in `device.changed`: the cloud keeps the latest, with only the fields that it knows, from every `hello`, refused ones included;
    - the app reads the device's `update`, with the cloud's `required`; `update` does not change the `etag`, and the app API sends no `ETag` header field;
    - its decision 9: the owner may start an install, switch automatic updates and choose the channel from the app, in the next protocol step, with the channel files' format and the announcement (IO-13).
  - ai-robot ADR-0014, decision 7: each channel (`stable`, `beta`) has a channel file, on GitHub Pages, naming the newest version, its bundle's address, size and SHA-256. The robot reads it once a day; its address is a setting, so that the cloud can serve it later with no change to the robot. The cloud "can hold a release back, or roll it out to a few robots first", and the robot still checks the signature and the version (SEC-11).
- **When a lowest moves:** after a release fixes a flaw that the cloud must no longer accept, between the cloud's own deployments, for one kind and model at a time.
- **Prior art** (read 2026-12-01):
  - **Matter's Distributed Compliance Ledger** keeps, for each vendor's product and software version, a `minApplicableSoftwareVersion`, "the lowest SoftwareVersion for which this image can be applied". It is data on the ledger, which an `EDIT_MODEL_VERSION` transaction changes, not a setting of the nodes that read it.
  - **Google Play's staged rollouts:** "your update reaches only a percentage of your users, which you can increase over time"; the percentage "won't increase automatically"; and a halted rollout reaches no more users.
  - **Mastodon's `tootctl`** is the server's command line, run in the server's environment (`RAILS_ENV`), with commands that change its state while it runs, such as `tootctl accounts modify`.
  - **Android's in-app updates**, immediate and flexible, which ADR-0016 maps to `required` and `available`.

## Decision

1. **A module of its own, above the devices:** the layers are `entry > updates > devices > accounts > shared`. The devices declare what they need of it as a port, `Lowests`, whose `allowed(models)` gives the lowests of the kinds and models asked; the api process gives them `updates.api.Updates`, which has it. The updates, above, may then use `devices.api`, as decisions 10 to 13 do: to announce a release on the link, to find a release's devices, and to relay the owner's requests.
2. **The lowests are data, in PostgreSQL** (schema `updates`), not configuration:
   - `link_lowests`: for each major of the cloud link, its lowest minor;
   - `software_lowests`: for each kind and model, the lowest software, as SemVer writes it, without build metadata.
   A kind and model with no lowest are held to none, and so is a major with no lowest. A lowest is raised in answer to a release, on the operator's schedule, not the cloud's: a setting would make it wait for a deployment and a restart of every replica.
3. **An operator changes them with `ai-cloud lowest`,** as Mastodon's operators use `tootctl`: `show`, `set-link MAJOR.MINOR`, `clear-link MAJOR`, `set-software KIND MODEL VERSION` and `clear-software KIND MODEL`, in the deployment's environment and with its `AI_CLOUD_DATABASE_URL`, as `ai-cloud migrate`. Each prints every lowest, as JSON. It refuses what no device could meet, before it writes: a major other than the one the cloud speaks, a minor above the newest it speaks, a version that SemVer cannot read, or a kind or model that a `hello` cannot name. It reads each value as text and checks it before anything uses it: `MAJOR` is up to three ASCII digits, as the cloud link's `$defs/version` writes one, so that a value too large for its column never reaches the database, whose error would name it. Its errors name no value (SEC-5), and exit with 2; clearing a lowest that there was not exits with 1.
4. **Each replica applies them at once and within `check_interval`:**
   - each `hello` reads the lowests of its kind and model, once the registry kept what it says, and again once its session is held, from when the checks see it: a lowest raised between the two reads reaches no check that runs meanwhile;
   - each check of a replica's sessions, every `check_interval` (20 s), reads those of every model that they have, in one query, and ends with `bye` `update_required` each session that the cloud would no longer open, as it ends a revoked device's with `revoked`. A session whose `leave` is in hand ends as its leave says, and the next check takes it if the leave fails: the device is removed, and hears `left`.
   No event announces a change: the check runs already, and bounds when a lowest applies.
5. **SemVer is the module's own code** (`updates/domain/versions.py`): its grammar in ASCII, matched whole, up to the 64 characters that the protocols carry, and its precedence, with numbers of any size. `vectors/versions.json` holds the cases on which libraries differ (ADR-0016, decision 3), and the cloud's tests run all of them.
6. **The device's report stays with the device,** in the registry (`devices.devices`), with what its `hello` says it is:
   - the version of the cloud link of its latest `hello` (`link_major`, `link_minor`), and its `update`, with only the fields that the cloud knows: `channel`, `automatic`, `available`, and `install`'s `version`, `state`, `progress` and `error` (SEC-14);
   - from every `hello` whose token and schema the cloud checked, before the lowests are read, so a refused one's are kept too; a `hello` without `update` keeps none;
   - from each `device.changed` with `update`, in a session of 3.8 or later, whole: it replaces the one before. A resuming `hello`'s applies first, then what the device sends again, in order;
   - not the device's `etag`, which only its name moves;
   - deleted with the registration, as everything the registry keeps of a device (PRIV-4).
   A report that the cloud fails to keep is answered with `error` `internal`, and the session goes on: the device's next report, or its next `hello`, brings it again.
7. **`required` is computed as the app reads,** from the device's latest `hello` and the lowests now: a major other than the one the cloud speaks, a minor below its major's lowest, or a software below its kind's and model's. A device last described before 3.8 has no link version kept, and its software alone counts until its next `hello`. One query reads the lowests of a page of devices.
8. **A major that the cloud no longer speaks** gets `410 Gone`, with the protocol's Problem Details, at each of `/device/v1/link` to the one below its own, before any token is read: a device that old updates first, whatever its token. A major above its own is a path that the cloud does not serve.
9. **The app API sends no `ETag` header field,** from any resource: the etag stays in the body, where `If-Match` and the body's `etag` take it, and the API answers no `GET` with `304`.

Designed with it, for the later protocol steps that ADR-0016 names, each in this module:

10. **Releases follow the published channel files.** The worker reads each channel's file, the one that ai-robot's releases publish on GitHub Pages, every period that the configuration sets, and keeps each release that it names: its kind and model, channel, version, bundle address, size and SHA-256. GitHub stays the one place where releases are built and signed (ai-robot ADR-0014, decision 7), and the cloud needs no way in from CI.
11. **A release reaches its devices in stages,** as Google Play's staged rollouts: to a share of the devices of its kind, model and channel, which the operator raises and may halt, with `ai-cloud release`. A device is in the share by a stable hash of its identifier, so that raising the share only adds devices. The cloud serves each device its channel's file, with the newest release whose share holds it, at the address that the robot's setting names. The format and the address are ai-platform's, in the channel files' format.
12. **The announcement (IO-13):** when a release reaches a device, as it is kept or its share is raised, the updates ask the devices, through `devices.api`, to send it on the link to each of its sessions; and the devices ask the updates, through their port, for the release to announce at each `hello`, so that a device that was away hears of it. The message is ai-platform's.
13. **The owner's requests** (ADR-0016, decision 9): starting an install, switching automatic updates, and choosing the channel, in the app API, under the device. The updates' routes check the person's role in the home, as the app API's roles allow, and relay the request to the device on the link through `devices.api`. The device applies it, as its own settings screen does (ai-robot ADR-0014), and its next report says what it applied: the cloud keeps no wish of its own beside the device's report.

## Alternatives considered

| Alternative | Why not |
|---|---|
| The lowests as required settings in `config/` | Raising one would wait for a deployment, and every replica's restart, after a release that the cloud must stop accepting; it is release data, as Matter's ledger keeps it. |
| The lowests in Redis | Redis keeps only what can be lost (the architecture); a lost lowest would let refused devices in again. |
| An event or a hint when a lowest changes | The check runs every `check_interval` already; an event would add a stream and a consumer to bound what the check bounds. |
| The device's report in the updates module | One device's record in two modules, which the registration's deletion would have to reach through an event; the report comes with `device` on the link, and the app reads them together. |
| The updates below the devices, which call `updates.api` | The announcement and the owner's requests need the link, which the devices hold: the updates could never send them without a cycle. |
| A SemVer library | The cases on which libraries differ are the ones that the vectors fix; the grammar and its precedence are a few dozen lines that run them all. |
| `410` for any major but the cloud's own, a newer one included | A device of a newer major than the cloud's needs no update: it meets a cloud that is behind. |
| The owner's wishes kept in the cloud, as a desired state | Two truths that can disagree, since the owner also changes them on the robot; the device's report is the one that the app shows. |
| The cloud pulls releases from GitHub's API instead of the channel files | Two formats for one release; the channel file is what the robot reads, and what the cloud serves in its place. |

## Consequences

- Positive:
  - an operator stops an old, flawed software at once, for one kind and model, while the cloud runs;
  - the app sees what each device runs, how its update goes and whether it must update, refused devices included;
  - every replica decides alike, from one store, within `check_interval`;
  - releases, rollouts, announcements and the owner's requests join one module, which holds no copy of what the device reports.
- Negative / accepted trade-offs:
  - a raised lowest reaches the sessions that a replica holds up to `check_interval` later, and each check costs a query whatever changed;
  - each `hello` that opens a session reads the lowests twice, the second time with one model only;
  - the lowest stops only an honest device (ADR-0016);
  - a device that the cloud knew before 3.8 is judged by its software alone until its next `hello`;
  - a session of 3.7 keeps no report from its `device.changed`, only from its `hello`s.
- Follow-up:
  - decisions 10 to 13, with ai-platform's channel files' format, the announcement and the owner's requests;
  - an operator's audit of who changed a lowest and when: `update_time` is kept now; the command's user is the deployment's.

## References

Retrieved 2026-12-01:

- ai-platform 1840855: [ADR-0016](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0016-device-updates.md), the cloud link 3.8 ([Updates](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/cloud/README.md#updates), [Update required](https://github.com/trungnguyen278/ai-platform/blob/main/protocols/cloud/README.md#update-required)), the app API 1.10, and `vectors/versions.json`.
- ai-robot [ADR-0014](https://github.com/trungnguyen278/ai-robot/blob/main/docs/decisions/0014-updates.md), decisions 6 and 7.
- [SemVer 2.0.0](https://semver.org/spec/v2.0.0.html), §2, §9 to §11.
- Matter's Distributed Compliance Ledger, [model transactions](https://github.com/zigbee-alliance/distributed-compliance-ledger/blob/master/docs/transactions/model.md): `ADD_MODEL_VERSION` and `EDIT_MODEL_VERSION`.
- Google Play Console Help, [Release app updates with staged rollouts](https://support.google.com/googleplay/android-developer/answer/6346149).
- Mastodon, [Using the admin CLI](https://docs.joinmastodon.org/admin/tootctl/).
- [RFC 9110](https://www.rfc-editor.org/rfc/rfc9110), §15.5.11 (410 Gone).

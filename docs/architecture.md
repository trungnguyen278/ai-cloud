# Architecture

> **Status:** accepted in [ADR-0001](decisions/0001-architecture.md) (the shape) and [ADR-0002](decisions/0002-stack.md) (the stack). Built so far: the `api` process; the `accounts` module, which serves the app API's sign-in (but for Apple), homes, and the page that an invitation's link opens; the `devices` module, which registers a home's devices at set-up, keeps their keys and their names, gives them their access tokens, but none to a device that names another registration than the one that bound it, which it holds until a person of its home sets it up again or the owner or a member confirms it, and holds their sessions on the control channel, with the presence that every replica reads, resumes a session on whichever replica its device reaches again, and ends one older than both sides once quiet, with `bye` `newer_version`, keeping the version of each device's latest session, by which the app reads what it reports, and removes a device that leaves its home before its factory reset, keeps the updates that each device reports, and apart from them its owner's choices, which a device that lost its data gets back in the cloud's hello, tells each device of the release that its channel offers it, and relays the update requests of the owner and the members to it on whichever replica holds its session, as it does their requests to open set-up, whose state it keeps as each device reports it, each request counted against a rate for its account and one for its device, in one step over both (the app API 1.24, with its 1.21's held devices and ai-platform's [ADR-0032](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0032-a-device-that-lost-its-data-set-up-again.md), [ADR-0028](decisions/0028-held-devices.md), 1.22's limits on the requests relayed and ai-platform's [ADR-0034](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0034-limits-on-relayed-requests.md), 1.23's fields by the session's version and ai-platform's [ADR-0035](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0035-fields-a-resumed-session-cannot-carry.md), and 1.24's `503` of a cloud that cannot serve, which [ADR-0029](decisions/0029-a-database-that-cannot-serve.md) and [ADR-0030](decisions/0030-an-outage-told-from-a-store-set-up-wrong.md) answer, [ADR-0010](decisions/0010-device-registrations.md), the cloud link 3.19, [ADR-0011](decisions/0011-control-channels.md), [ADR-0013](decisions/0013-resuming-sessions.md), [ADR-0015](decisions/0015-update-notices-and-requests.md), [ADR-0025](decisions/0025-opening-set-up.md) and [ADR-0026](decisions/0026-setup-in-an-older-session.md)); the `updates` module, which keeps the lowest versions that devices and the cloud link must be, refuses those below, tells the app which devices must update ([ADR-0014](decisions/0014-updates.md)), and reads the update channels' files in each replica of the api ([ADR-0015](decisions/0015-update-notices-and-requests.md)); the `drop_ins` module, which keeps the service's switch of Drop In, off at first, that an operator turns with `ai-cloud drop-in`, while `devices` keeps each device's Drop In setting as it reports it, and relays the changes of it that the owner and the members make while the switch allows Drop In, and, where a deployment names a LiveKit server, the Drop Ins themselves: a room for each, a token for each of its two participants, the device's join seen through LiveKit's server API, every end that the cloud link and the switch make, and those of a person who goes from the home and of a session that ends, and the records, which the owner reads and deletes, one at a time or all those that have ended at once, and a member reads of their own, until `drop_in_retention` (the cloud link 3.15; the app API 1.20 and ai-platform's [ADR-0030](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0030-deleting-drop-in-records-at-once.md); the app API 1.18 and ai-platform's [ADR-0028](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0028-a-home-without-admins.md); [ADR-0020](decisions/0020-drop-in.md), [ADR-0021](decisions/0021-livekit-rooms.md) and [ADR-0022](decisions/0022-drop-in-records.md)); the `conversation` module, which, where a deployment names a LiveKit server, opens the conversations that the devices ask for: each kept before its room, which LiveKit dispatches the agent to as the cloud makes it, within `open_timeout`, then ended in each of the ways that the cloud link makes, and forgotten with its home, at once with its device's removal, or past `ended_retention` ([ADR-0031](decisions/0031-conversations.md)); the `agent` process, which holds each of them in a process of its own, finds its turns, tells the device of them as the cloud link says, and ends it, with Gemini Live, or, where a deployment has no key for it, an engine that says back what it hears ([ADR-0032](decisions/0032-the-agent-process.md), [ADR-0033](decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)), counting what each turn takes of its models against the day's budget, which every process shares ([ADR-0034](decisions/0034-metering-and-the-daily-budget.md)); and the `worker` process, which relays the modules' domain events and hands them to their consumers ([ADR-0009](decisions/0009-domain-events.md)), among which the close of each ended Drop In's or conversation's room, the forgetting of a deleted home's Drop Ins and conversations, and the end of those of a person who goes from a home or of a session that ends, and sweeps what is past its time: the sessions left unused, the expired invitations and challenges, the first answers past their retention ([ADR-0016](decisions/0016-sweeps.md)), and the Drop Ins that no request waits for any more, that ended before their device joined, or whose device or room is gone, and the records past `drop_in_retention` ([ADR-0021](decisions/0021-livekit-rooms.md)), and the conversations whose device or room is gone, or that ended more than `ended_retention` ago ([ADR-0031](decisions/0031-conversations.md)).

The cloud is the AI of every device in the project, and runs what a fleet of devices needs: their identity, their owners, set-up, updates, operations. The robot is the first device; more kinds will come, and more owners, devices and languages. The cloud must grow with them without being rebuilt, while one person runs it on little money. Its first owner is its maker ([Phases](#phases)).

## Principles

1. **Modules with boundaries, in one codebase** (a modular monolith, as Shopify's). Each module owns its data and offers a public API. No module reaches into another's internals, and CI checks it.
2. **Ports and adapters, as on the robot.** Every outside service (AI providers, LiveKit, storage, push, weather…) sits behind a port. Configuration chooses the adapters, and simulated ones serve tests and running without accounts.
3. **Contracts are defined once, in ai-platform:** the device link, set-up, the app's API.
4. **Cost is a design constraint.** Every call to a paid service is metered, bounded and replaceable ([Budget](#budget-ai-on-little-money)).
5. **A device is the authority on itself.** The cloud acts on it only through the capabilities it declares, within its owner's safety classes.
6. **Privacy by design.** No audio is kept unless the owner asks. Logs and metrics carry no content (PRIV-5). The owner can see and delete what the cloud keeps (PRIV-4).
7. **One machine to start, more of the same to grow.** Every part runs on one host, and scales by running more copies, not by changing code.

## The big picture

```
                 ┌──────────────────────────────── ai-cloud ────────────────────────────────┐
 device ─WebRTC─▶│ LiveKit ◀──▶ agent    conversation · memory · skills                      │
 device ─HTTPS──▶│ api                   accounts · devices · updates · operations           │──▶ providers
 app ───HTTPS───▶│ api                                                                       │    (adapters):
 app ◀──push─────│ worker                events · schedules · notifications                 │    AI, weather,
                 │              PostgreSQL (+pgvector) · Redis · object storage             │    push, …
                 └──────────────────────────────────────────────────────────────────────────┘
```

Devices keep a control channel to `api` at all times, a WebSocket, and join a LiveKit room only to talk, one for each conversation (the cloud link 3.8, [ai-platform ADR-0006](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0006-two-channels.md)):
- every call to a device goes through `devices`, on its control channel, whoever makes it: the agent, a reminder, the app;
- a conversation's turns and answers go between the agent and the device, in the room, with the audio.

In phase one LiveKit is LiveKit Cloud ([ADR-0004](decisions/0004-hosting.md)). The cloud makes a Drop In's room itself, gives each of its participants a token, and closes it at its end; a deployment that names no LiveKit server offers no Drop In ([ADR-0021](decisions/0021-livekit-rooms.md)). It makes the room of a conversation that a device asks for alike, with the agent dispatched to it by name, within `open_timeout`, less than the device waits for its answer; a deployment that names no LiveKit server opens no conversation either ([ADR-0031](decisions/0031-conversations.md)).

## Process roles

The same package runs as three processes, each started by its own entry point:

| Process | What it runs | Grows by |
|---|---|---|
| `api` | FastAPI: devices' control channels and tokens, set-up's registration, the app's API, administration | more replicas, which share nothing but PostgreSQL and Redis: each holds the control channels of the devices connected to it ([ADR-0011](decisions/0011-control-channels.md)) |
| `agent` | LiveKit Agents' server: each conversation in a process of its own, in its room ([ADR-0032](decisions/0032-the-agent-process.md)) | more of them, on one machine or many, among which LiveKit shares the conversations |
| `worker` | Background work: delivering domain events, schedules (sweeping what is past its time, reminders, rollouts, memory upkeep), notifications | more workers on the queue |

`migrate` runs once for each deployment, after the old processes stop and before the new ones start: it brings each module's tables to its newest migration ([ADR-0008](decisions/0008-data-and-tokens.md)).

## Modules

| Module | Owns |
|---|---|
| `accounts` | Homes and their members: people with roles, and profiles for those who never sign in; sign-in ([ai-platform ADR-0008](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0008-sign-in.md)); invitations ([ai-platform ADR-0005](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0005-homes.md)) |
| `devices` | The registry: each device's key, kind, model and software, its home and its name there, set-up's registrations, its tokens, its health, the updates it reports and its owner's choices of them, and whether set-up is open on it ([ADR-0025](decisions/0025-opening-set-up.md)), and what binds it into its home, by which the cloud holds it for its home ([ADR-0028](decisions/0028-held-devices.md)). Each device's session on its control channel, the one way to call its tools, and the catalogue of those that it offers, kept for the conversations ([ADR-0035](decisions/0035-the-assistant-acts-on-its-device.md)). The control channel is a port: a WebSocket today, other kinds for devices that cannot keep one |
| `conversation` | Conversations: those that the devices ask for, each kept before its room, which LiveKit dispatches the agent to ([ADR-0031](decisions/0031-conversations.md)); the agent, its turns and its engine, behind a port ([ADR-0032](decisions/0032-the-agent-process.md)), which is the cloud's own client of Gemini Live ([ADR-0033](decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)); what they take of their models each day, and its budget ([ADR-0034](decisions/0034-metering-and-the-daily-budget.md)); to come, the persona for each kind of device and language, the tools of a turn, barge-in, fillers, confirmations |
| `memory` | What a conversation remembers, summaries across conversations, long-term facts with their embeddings; retention and deletion |
| `skills` | The cloud's own tools: time and the lunar calendar, weather, timers and reminders, knowledge, and more as they come. Each is an MCP server, run in the process or apart |
| `updates` | The lowest versions that devices and the cloud link must be, which an operator changes with `ai-cloud lowest` ([ADR-0014](decisions/0014-updates.md)); the update channels' files, which each replica of the api reads, and the release that each offers a device ([ADR-0015](decisions/0015-update-notices-and-requests.md)) |
| `drop_ins` | Drop In: the service's switch, which an operator turns with `ai-cloud drop-in` and every replica reads at each decision, and a device's Drop Ins, their rooms and their records ([ADR-0020](decisions/0020-drop-in.md), [ADR-0021](decisions/0021-livekit-rooms.md), [ADR-0022](decisions/0022-drop-in-records.md)) |
| `operations` | Health and metrics from devices, usage and cost metering, quotas, administration |
| `notifications` | Push to the app, and email |
| `shared` | Configuration, identifiers, errors, JOSE, the protocols' schemas read from `platform/`, the catalogs of the texts that people read, the app API's conventions, domain events' outboxes and their delivery, observability |

Each module has the same shape:

```
<module>/
├── api.py        what other modules may call: the only import they may make (and, for the agent
│                 process alone, conversation/agent.py, which loads LiveKit's real-time library)
├── domain/       its rules and types, without I/O
├── ports/        what it needs from outside
├── adapters/     the ports' implementations: real services, and simulated ones
├── service.py    its use cases, joining the domain and the ports
├── routes.py     its HTTP endpoints, if it has any, served by the api process
├── settings.py   its table of the configuration
└── db/           its tables, in its own Postgres schema, and their migrations
```

`routes.py` or `service.py` may grow into a package of that name, as in `accounts`, and what imports it does not change.

## How modules talk

- **Within a process**, through each other's `api.py`, each module calling only those below it: `updates`, `drop_ins` and `conversation`, which call none of the others, then `devices`, then `accounts`, and `shared` beneath them all, which an import contract keeps. A module that needs one above it declares a port, which the process fills: `devices` asks `updates` for the lowest versions through its port `Lowests` ([ADR-0014](decisions/0014-updates.md)), and for the releases that the channels offer through its port `Releases` ([ADR-0015](decisions/0015-update-notices-and-requests.md)); it asks `drop_ins` whether the service allows Drop In through its port `DropInSwitch` ([ADR-0020](decisions/0020-drop-in.md)); and its port `Conversations`, which `entry` composes over `conversation` and `drop_ins`, opens, reads and ends a device's conversations of either module ([ADR-0031](decisions/0031-conversations.md)).
- **Across processes, and for what follows a change**, through domain events. A module writes its event in the same transaction as the change (a transactional outbox), and `worker` delivers it through a queue. When `accounts` deletes a home, for example, `devices` revokes its devices; when `devices` removes a device, `conversation` forgets its conversations.
- **In a conversation**, the agent gives the model one list of tools, all of them MCP: the device's, which `devices` calls on the device's control channel, as far as a gate lets them through ([ADR-0035](decisions/0035-the-assistant-acts-on-its-device.md)), and the skills', in the process or over the network. A third party's skill would be one more MCP server.
- **Events** carry a version, and arrive at least once and in any order, so every consumer is idempotent and does not count on an order ([ADR-0009](decisions/0009-domain-events.md)):
  - each module has its outbox in its own schema, and writes an event through its transaction's port;
  - `worker` relays each outbox to the module's stream in Redis, `<module>:events`, each event at the place its outbox gave it, and hands it to every consumer of its type;
  - a consumer is a consumer group, `<module>.<what it does>`. An event its handler fails is tried again later, each time after twice as long, and after too many tries goes to its module's dead letters, with an error in the log;
  - a module sees `Outbox`, `DomainEvent`, `Event` and `Consumer`, never the queue, which an import contract keeps from it.
- **Sweeps** remove what a module's requests no longer use, once it is past its time: each module gives `worker` its `Sweep`s, `<module>.<what it removes>`, which every worker runs as it starts, then every interval, a batch at a time, skipping the rows that a request holds ([ADR-0016](decisions/0016-sweeps.md)).

## The conversation pipeline

The shape is decided here; the providers are chosen in ADR-0003, and chosen again from Google's pages of 2026-12-23 in ADR-0017, with how the cloud ends a turn and infers the model's silence. The first of them, Gemini Live, is built, behind the port `Engine` of `conversation` ([ADR-0033](decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)).

- **Two kinds of engine, behind one port:**
  - cascaded: speech recognition, a language model, then speech synthesis, all streaming;
  - realtime: one speech-to-speech model.

  Configuration chooses the engine per language and per budget, and a session can fall back from one to the other.
- **A turn:**
  1. A wake word opens a conversation, and the device streams what it hears until the conversation ends. The cloud finds the turns in it.
  2. The cloud decides the end of speech (ai-robot ADR-0012). LiveKit's turn detector has no Vietnamese, so ADR-0003 chooses how, and ADR-0017 chooses again: Gemini's own detection, or the manual mode driven by a recognizer's. Configuration says which.
  3. The cloud judges whether the turn was meant for the device, since people talk around it, and a television too. It uses the Live model's proactive audio where the model has it (Gemini 3.1 Flash Live does not), or a check of what was said. A turn that was not meant for the device is dropped with `turn.cancel`, and a conversation that holds nothing else is ended (ai-robot ADR-0018, accepted, as ai-platform ADR-0026 amends it).
  4. A router answers what it can without a model (the time, a timer, a status), sends chat to a small, fast model, and knowledge to a stronger model or a skill.
  5. Tools run: the device's capabilities and the cloud's skills.
  6. The answer streams as speech, with expressions and moods for the device.
  7. After the turn, `worker` decides what to remember.
- Fillers, confirmations, barge-in and memory in tiers come from Luni Cloud's Agent Brain v2, and live in `conversation`'s domain.

## Budget: AI on little money

- **Chains of providers.** Each stage of the pipeline has an ordered chain of providers, official free tiers first, with health checks and fallback, configured per language. [providers.md](providers.md) lists the free tiers, checked every three months.
- **Official interfaces only, in a release.** Scraped pages and unofficial endpoints (Luni Cloud used Google's AI Mode through a browser, edge-tts, gTTS and Google's Web Speech) break without notice and breach their terms. They may be adapters for development, never in a release's configuration.
- **Metering.** Every call records its provider, its model, its units (tokens, seconds of audio, characters) and their estimated cost, in the day's totals, which name nobody ([ADR-0034](decisions/0034-metering-and-the-daily-budget.md)).
  - Phase one has one daily budget for the whole cloud (ADR-0003, decision 3), in dollars, of which each conversation under way holds what its next turn may cost; quotas for each home and each device come when others join, as the [growth](#growth) table has them.
  - When a budget runs out, the chain moves to the next free option, or the answer degrades: shorter, or the face alone. Past the last of them, which today is the one engine, a device that asks is told `limit_reached`, and gives a cue of its own, without words, as the cloud link has it (Conversations). It is never silence.
- **Caching:** speech for fixed phrases (fillers, confirmations), embeddings, and the skills' results (weather), each for its time.
- **Cheap first.** Rules and a small model decide most turns; a strong model works only when a turn needs knowledge.

## Data

- **PostgreSQL** is the source of truth: one schema per module, migrations per module, and pgvector for the embeddings of `memory`. While it cannot serve, its connections refused, lost or all busy, or a statement unanswered within `command_timeout`, each engine raises `DatabaseUnreachable`, and every request that needs it is answered `503` with no `Retry-After`, `temporarily_unavailable` at the OAuth endpoints, by one handler in `shared/problems.py`; the pool warns once for each cause while it gives no connection. A password refused or a certificate that does not verify is no outage: the server answers it `500` and logs it ([ADR-0029](decisions/0029-a-database-that-cannot-serve.md), [ADR-0030](decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)).
  - A module's migrations are a branch of the one Alembic environment, beside its tables, with its version table in its schema ([ADR-0008](decisions/0008-data-and-tokens.md)).
- **Each module's data is its own.** Other modules refer to it by identifier only: no foreign keys or joins across schemas, and reads go through the owner's `api.py`. A module's tables can then move to a database of their own.
- **Everything that grows with use carries `home_id`** ([ai-platform ADR-0005](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0005-homes.md)), so that the data can be partitioned or sharded by home. High-volume tables (usage, health reports, turns) are partitioned by time, and their old partitions dropped as their retention says.
- **Redis** holds only what can be lost: caches, rate limits, presence, the sessions that devices may resume, the event queue (Redis Streams). Losing it loses nothing that matters: each outbox keeps its events for their retention, and the relay writes again what a stream lost. While it cannot count, every rate refuses, with `503` and no `Retry-After`, and so does every request that needs it while it cannot be reached, serves as a replica or has its memory full, whether before a rate or after one has counted, which gives back what Redis did not carry; `shared/redis.py`'s `unreachable` says which errors are such an outage. Credentials that it refuses, or a certificate of its that does not verify, are no outage: the server answers them `500` and logs them ([ADR-0027](decisions/0027-rates-without-redis.md), [ADR-0029](decisions/0029-a-database-that-cannot-serve.md), [ADR-0030](decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)).
- **Object storage**, S3-compatible, holds backups and exports. Audio is not kept unless an owner asks.
- **Retention:** each table says how long it keeps its rows, and an owner's data can be deleted (PRIV-4).

## Interfaces

All are defined in ai-platform, which the cloud pins at `platform/`:

| With | How |
|---|---|
| Devices | The cloud link: a control channel always on (a WebSocket), and a LiveKit room to talk ([ai-platform ADR-0006](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0006-two-channels.md)) |
| The app | The app API over HTTPS (`platform/protocols/app/`: it signs people in, keeps their homes, and registers and names their devices), and push |
| Set-up | The registration that the app relays (the set-up protocol), through the app API's devices |

## Texts that people read

A page or an e-mail takes its texts from the catalogs in `locales/`, by message ID, along the person's languages, then in English ([ai-platform ADR-0007](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0007-catalogs.md) and [ADR-0020](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0020-python-messageformat.md)):
- `shared/catalog.py` alone uses the MessageFormat library and its locale data, which an import contract keeps. Both are pinned exactly: another release may format otherwise.
- `Catalog(catalogs, preferred)` takes the languages that a person prefers, in order. `text` isolates the values, for a screen or an e-mail; `plain_text` does not, for data, logs and speech.
- A message that is missing falls back to the next language. One that fails does too, and the log names the message, the language and the error's type, never the values.
- A request's languages are its `Accept-Language`, by weight, which `shared/languages.py` reads: the first `max_languages` of them, and none longer than `max_language_length`, which is passed over before it is parsed, as anyone can write anything there. Babel is asked for the scripts and regions that CLDR knows only, since it keeps every name that it was asked for.
- The api reads the catalogs before it serves, and a catalog that cannot be read stops its start, as a wrong configuration does.

## Pages

The api serves one page to a browser, `/join`, which an invitation's link opens (the app API, Invitations; [ai-platform ADR-0009](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0009-people-in-a-home.md)), at the cloud's public pages' address, which the link holds ([ai-platform ADR-0022](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0022-hostnames.md)). It opens the invitation in the app, or says how to get the app:
- It belongs to `accounts`, whose `routes/pages/` holds its template, script and style. Jinja2 escapes every value that goes into it.
- **The invitation's code is the link's fragment,** which a browser sends to nobody. So the cloud answers everyone alike, says nothing of the home, and has no code to log. The page's own script puts the code in the app's link, which opens when the person presses the button.
- **It loads nothing.** The script and the style are written into the page, and its Content Security Policy names their hashes and allows nothing else. No cache keeps it, and no search engine lists it.
- **Its button opens the app by the app's identifier,** which is its scheme too: `vn.io.orbitai.app://join#<code>` (ADR-0022, decision 4).
- **Beside it, the files that bind the app to the address,** so that a phone with the app opens the link in it at once: Android's `/.well-known/assetlinks.json` and Apple's `/.well-known/apple-app-site-association`, each JSON, answered without a redirect, and naming the app's signing certificates or its team, which the deployment gives (Google's [website associations](https://developer.android.com/training/app-links/configure-assetlinks) and Apple's [Supporting associated domains](https://developer.apple.com/documentation/xcode/supporting-associated-domains), read 2026-12-22). A deployment that names neither answers `404` for its file. Apple's binds `/join` alone.
- The address, the app's name and identifier, its certificates and team, its pages in the stores and the number of languages read are `[accounts.join]`'s.

## Security

- **Devices** prove themselves with keys in their TPMs, which buy short-lived tokens for their control channel (ai-robot ADR-0010). Each conversation's room has a token of its own. The cloud acts within the safety classes they enforce.
- **People** sign in with Google or Apple, to accounts the cloud keeps, and get the cloud's own tokens: short-lived access tokens, and refresh tokens rotated on every use ([ai-platform ADR-0008](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0008-sign-in.md)). Every request is confined to the account's homes and their devices (SEC-6).
- **Secrets** come from the environment or a secret store, and are never logged. In production, each is a file that Compose mounts, which its `_FILE` variable names, or which Redis reads as its configuration: none is on a command line ([ADR-0018](decisions/0018-deployment-hardening.md)).
- **Each name its own paths** (ai-platform's ADR-0022, decision 2). The api answers at three names, which the configuration gives: the app's, `[app_api] address`, for `/app/`; the devices', `[devices] server`, for `/device/`; and the public pages', `[accounts.join] address`, for the rest. `entry/hosts.py` refuses a request whose `Host` names none of them, or not exactly one, with `400`, as Starlette's `TrustedHostMiddleware` and Django do, and answers `404` on one name for another's paths. `shared/hostnames.py` reads a name alike in a request and in the configuration, which takes no name that a request could not give. `/health` answers on each. A name is read as DNS reads it: in any case, and with or without its final dot and its port.
- **Limits** on rates and sizes at the edge (SEC-15) also bound what an abuser can cost. What one device can take of a replica is bounded ([ADR-0012](decisions/0012-what-one-device-can-exhaust.md)): the frames it sends below its messages; how often it opens its control channel, and how many connections a replica takes from all devices together, counted once a token verifies so that no host without one can refuse a device, each answered with when to try again; the messages it sends, and the length of their text, however often it connects; and its connection, cut once closed even if it reads nothing. What any request may bring is bounded in the api itself, which is also reached without the proxy: its target, its head and its fields in the api's own HTTP protocol, with 414 and 431, and its body in the app, at the app API's 64 KiB ([ADR-0019](decisions/0019-what-a-request-may-bring.md)). The proxy adds Cloudflare's own limits: a URL of 16 KB and request headers of 128 KB in all ([connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/), read 2026-12-23), and a body of 100 MB on the Free and Pro plans ([upload limits](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/), read 2026-12-26). A WAF custom rule, of which the Free plan has five, with every action but Log ([custom rules](https://developers.cloudflare.com/waf/custom-rules/)), can bound a URL below 16 KB, as `len(http.request.full_uri) gt 8192` with Block would, and one header's length: neither [`len()`](https://developers.cloudflare.com/ruleset-engine/rules-language/functions/) nor [`http.request.full_uri`](https://developers.cloudflare.com/ruleset-engine/rules-language/fields/reference/http.request.full_uri/) names a plan. No rule bounds the headers' size in all, which no function adds up, nor a body's, since [`http.request.body.size`](https://developers.cloudflare.com/ruleset-engine/rules-language/fields/reference/http.request.body.size/) needs Enterprise, and cloudflared's [origin parameters](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/origin-parameters/) bound no size (all read 2026-12-26). Nothing relies on the proxy's limits, since the api bounds the URL and the head itself. The requests that the cloud relays to a device count against `relay_rate`, for the account, and `device_relay_rate`, for the device, in one script of Redis over both keys, so that one that either refuses counts for neither; `device_relay_rate` is held to the app API's most, which bounds the set-up codes that a device takes (SEC-16, ai-platform's ADR-0034).
- **What it reads.** Every JSON text the cloud takes, a device's message, an app's body or the claims of a provider's ID token or of a device's registration or assertion, is I-JSON that holds no U+0000 and nests at most 64 deep ([ai-platform ADR-0014](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0014-json-every-side-can-hold.md)). What is not, it refuses whole, before it keeps any of it, and says why without naming a value. It refuses repeated names too, which I-JSON forbids, so that no value goes unchecked: Python's reader would drop all but the last.
- **Keys rotate.** The keys that sign rooms' tokens, and those that verify sessions, are replaced on a schedule, and the old ones honoured until their tokens expire.
- **The law.** Personal data follows the law where the owners live, Vietnam's first. ADR-0006 settles it before the first real users. The products are for adults, not directed to children (PRIV-7).

## Observability

- Structured logs, without content. A library whose records below `WARNING` name what no log may is held at `WARNING`: httpx2, which logs each request's whole address at `INFO`, and httpcore2 below it, which logs each step of a request at `DEBUG` with the answer's header fields (`shared/logs.py`). WebRTC's own records, which LiveKit's library hands on, are dropped at any level: they hold the addresses and the passwords of a room's connections. So are the fields that LiveKit Agents marks as a person's words. An error of a model's SDK is named by its type, its code and its place, since its text can hold a message whole. websockets, which logs at `DEBUG` each header of a WebSocket handshake, a device's token among them, and each frame, to uvicorn's error logger, logs none of them (`entry/websocket.py`), nor as the client of a model's API, whose key is in such a header. A database error holds no values of its statement or of its row, which hold names, emails and hashes of tokens: `create_engine`, in `shared/database.py`, has SQLAlchemy leave them out, and clears the detail that PostgreSQL adds, from asyncpg's error and from SQLAlchemy's copy of it. PostgreSQL's own log is the deployment's.
- Metrics for each turn's latency (from the end of speech to the first sound), and for each provider's errors and cost.
- Traces across `api`, `agent` and `worker`, with OpenTelemetry.
- Objectives, set before launch: the share of turns answered within a target latency, and the cloud's availability.

## Deployment

- **Containers:** `api`, `agent`, `worker`, the LiveKit server, PostgreSQL, Redis, and the tunnel's connector, cloudflared, which is the api's proxy.
  - Docker Compose runs them on one host to start, as Luni Cloud did: [`deploy/`](../deploy/README.md) holds the production deployment, its image and the tunnel's routes. `migrate` runs once the old `agent`, `api` and `worker` have stopped, the agent first, which waits for its conversations. Each container runs on a read-only file system, and each image is pinned by its digest, which Dependabot renews ([ADR-0018](decisions/0018-deployment-hardening.md)).
  - The same images run later on a rented server or on Kubernetes.
- **Phase one** runs on a machine at home, reached through a Cloudflare Tunnel (HTTPS and WebSockets only), with media through LiveKit Cloud's free plan. No port opens at home ([ADR-0004](decisions/0004-hosting.md)). Devices at home would talk through a LiveKit server at home instead, and reach the cloud on the home network: proposed in [ADR-0007](decisions/0007-media-at-home.md).
  - **The tunnel's ingress** is `http://`, to the api over Compose's network, and keeps the `Host` that the client sent, by which the api routes. cloudflared then copies a WebSocket's bytes each way once the origin answers `101`, and frames pass as they came: `proxyHTTPRequest` in `proxy/proxy.go` hands the connection to `stream.Pipe`, one `cfio.Copy` a direction in `stream/stream.go` ([cloudflared](https://github.com/cloudflare/cloudflared), `master`, read 2026-11-23). A `tcp://` or `ssh://` ingress would carry TCP inside a WebSocket of cloudflared's own instead (`websocket/connection.go`), which reads whole messages and sends Pings every 54 s.
  - **The edge is closed source.** Cloudflare's [WebSockets](https://developers.cloudflare.com/network/websockets/) page says nothing of whether its edge splits or joins fragments, or sends or answers Pings (read 2026-11-23). The cloud link's Frames stay enforced, with 1008 past them ([ADR-0012](decisions/0012-what-one-device-can-exhaust.md)). Before production, a test through a real tunnel, from a client built as the device's is (aiohttp), sends messages whole and in fragments, under 1 KiB among them, and Pings at the rate the link allows; the `api`'s logs show what came, and a session that ends `flooded` there names the edge.
  - **The edge's idle timeout.** Cloudflare closes a WebSocket "when no data is transmitted in either direction for a period of time", gives no value, and asks for a heartbeat (WebSockets). Its [connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/) give a proxy read timeout of 125 s and an idle timeout of 900 s, the shorter of a Tunnel's and the edge's applying (read 2026-11-23); about 100 s for WebSockets comes from community reports only, unconfirmed. The device's `ping` every `[devices.link] ping_interval`, 20 s, and the cloud's `pong` are text messages, data whatever the edge makes of WebSocket's own Pings, so a quiet session sends some every 20 s, a fifth of 100 s: the interval stays well under it. Cloudflare's restarts end WebSockets too (WebSockets), and the device connects again (the cloud link's Resuming a session).
- **Environments:** development, with simulated providers and no accounts; production.

## Phases

The architecture is for many owners; the cloud is built for one first, its maker, with one home and one robot. It opens to others once its functions are complete. Each phase builds part of the same design, and nothing that a later phase replaces:

- **From the start:** whatever is costly to add later. That means the data's model (homes, people and roles), identity (accounts and devices' keys), the protocols and their versions, ports and adapters, and privacy by design.
- **When others join:** what only many owners need.

| | Phase one: the maker alone | When others join |
|---|---|---|
| Homes and people | Several homes, their people and roles, profiles and invitations: the whole of the app API 1.1, which the owner chose to build at once (2026-11-03) | The limits on them, which the configuration sets, as use requires |
| Sign-in | The owner's account, through the same sign-in others will use ([ai-platform ADR-0008](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0008-sign-in.md)) | More accounts |
| Budget | One daily budget for the whole cloud, a guard against runaway costs | Quotas per home and per device |
| Hosting | One host (ADR-0004) | The [growth](#growth) table |
| Data and the law | The owner's own data | ADR-0006 settled and applied before the first other owner: consent, retention, deletion, export |
| The cloud's releases | Deployed when the owner is ready | Feature flags and releases in stages |
| Operations | Logs and metrics | Alerts, an administration console, support |

## Growth

How each part grows, should the project grow a lot. None of it changes a module's code: each step is a new adapter, a deployment, or a split along a boundary that already exists.

| Part | To start | When it grows |
|---|---|---|
| `api` | One replica, behind cloudflared | More replicas, behind a reverse proxy between the tunnel and them |
| `agent` | One, for ten conversations at once | More of them, among which LiveKit shares the conversations ([ADR-0032](decisions/0032-the-agent-process.md)) |
| LiveKit | One server | A cluster, then servers in several regions. Each conversation's start already names the server the device joins, so it can choose by region. |
| PostgreSQL | One database, a schema per module | A connection pooler and read replicas; a module's schema moved to a database of its own; then tables sharded by home |
| Events | Redis Streams | NATS or Kafka, behind the same port |
| Memory's search | pgvector | A vector store of its own, behind `memory`'s port |
| AI providers | Official free tiers, metered | Paid tiers chosen by measured unit cost; models of our own, once volume pays for them; a home's own API keys, if its owner brings them |
| Skills | In the process | MCP servers apart, then third parties' |
| Devices | One kind, on a WebSocket | More kinds, each declaring its capabilities; control channels of other kinds for devices that cannot keep a WebSocket |
| The cloud's releases | One image | Feature flags by home or device, so that a change rolls out in stages |
| The team | One person | Each module with its owners (CODEOWNERS), its tests and its migrations; a module that must scale apart becomes a service along its boundary |

## Repository layout

```
ai-cloud/
├── platform/            ai-platform, pinned
├── src/ai_cloud/
│   ├── shared/          and migrations/: the Alembic environment of every module
│   ├── accounts/  devices/  conversation/  memory/
│   ├── skills/  updates/  drop_ins/  operations/  notifications/
│   └── entry/           api.py · websocket.py · migrate.py · lowests.py · drop_ins.py · agent.py · worker.py
├── config/              base.toml, and one file per environment
├── locales/             the texts that people read, one catalog per language
├── tests/               per module, and end to end against a simulated device
├── tools/               what a person runs by hand, in no image: the live test of the models
├── deploy/              Compose files: development's stores, and the production deployment
└── docs/
```

## From Luni Cloud

Luni Cloud was the preview. What it taught, and what changes:

| Luni Cloud | Here |
|---|---|
| One AI service behind HTTP endpoints (`/chat`, `/stt`, `/tts`) | A streaming pipeline in a LiveKit Agents worker |
| The robot on a WebSocket, with a device token and its MAC address | The cloud link 3.2: a WebSocket for the session, WebRTC only to talk; keys in a TPM, short-lived tokens |
| Memory in Redis Stack | PostgreSQL with pgvector; Redis only for what can be lost |
| Free tiers, including unofficial endpoints, in fallback chains | Chains of official free tiers, metered and bounded |
| Agent Brain v2: router, fillers, confirmations, barge-in, memory in tiers | Kept, in `conversation`'s domain |
| Docker Compose behind a Cloudflare Tunnel | Kept, for HTTPS and the control channel; media through LiveKit Cloud (ADR-0004) |

## Decisions

| ADR | Decides |
|---|---|
| [0001](decisions/0001-architecture.md) | This architecture |
| [0002](decisions/0002-stack.md) | The stack: Python, LiveKit Agents, FastAPI |
| [0003](decisions/0003-conversation-pipeline.md) | The conversation pipeline: Gemini Live first, a chain of free tiers behind it |
| [0004](decisions/0004-hosting.md) | Hosting: one machine at home behind a tunnel, LiveKit Cloud for media |
| [ai-platform 0008](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0008-sign-in.md) | Signing in: the cloud's own accounts, reached with Google or Apple |
| ADR-0006 | Personal data and the law |
| [0007](decisions/0007-media-at-home.md) | Media at home: devices at home talk through a LiveKit server at home (proposed) |
| [0008](decisions/0008-data-and-tokens.md) | Data and tokens: SQLAlchemy Core on asyncpg, Alembic, Redis, and PyJWT |
| [0009](decisions/0009-domain-events.md) | Domain events: an outbox in each module, relayed by the worker to Redis Streams |
| [0010](decisions/0010-device-registrations.md) | Registering devices: challenges in PostgreSQL, used in the registration's transaction |
| [0011](decisions/0011-control-channels.md) | The devices' control channels: sessions in the replica that holds them, presence and hints in Redis |
| [0012](decisions/0012-what-one-device-can-exhaust.md) | What one device can exhaust: its frames, connections, handshakes and reading, bounded |
| [0013](decisions/0013-resuming-sessions.md) | Resuming a session: one record a device in Redis, written only by the connection that holds it |
| [0014](decisions/0014-updates.md) | Updates: the lowests in PostgreSQL, which an operator's command changes; the device's report kept with the device |
| [0015](decisions/0015-update-notices-and-requests.md) | Update notices and requests: the channels' files read by each replica, and the app's requests relayed over Redis to the session's replica |
| [0016](decisions/0016-sweeps.md) | The worker's sweeps: what is past its time, removed in every worker by batches that skip what a request holds |
| [0017](decisions/0017-voice-models.md) | The voice conversation's models: Gemini 4 Live first, a cascade of free tiers behind it, each turn's silence inferred |
| [0018](decisions/0018-deployment-hardening.md) | The deployment, hardened: read-only containers with file secrets, a worker's heartbeat, pinned images that Dependabot renews, and a CI job that upgrades over rows |
| [0019](decisions/0019-what-a-request-may-bring.md) | What a request may bring: its head bounded in the api's own HTTP protocol, its body in the app |
| [0020](decisions/0020-drop-in.md) | Drop In in the cloud: its own module, the service's switch in PostgreSQL, the device's setting in the registry, given back to none since ai-platform's ADR-0035 |
| [0021](decisions/0021-livekit-rooms.md) | Drop In's rooms: one LiveKit room for each, made and closed by the cloud, a token for each participant, the device's join seen through the server API |
| [0022](decisions/0022-drop-in-records.md) | Drop In's ends from the accounts, and its records: each session's end told as an event, the records served to the home and swept after `drop_in_retention` |
| [0025](decisions/0025-opening-set-up.md) | Opening set-up in the cloud: the device's `setup` in the registry as it last reported it, `setup.open` relayed as an update request |
| [0026](decisions/0026-setup-in-an-older-session.md) | A session of 3.15 that a `hello` of 3.16 resumes: the registry forgets the `hello`'s `setup`; amended by ai-platform's ADR-0035, which drops each field that a session cannot carry |
| [0028](decisions/0028-held-devices.md) | Held devices in the cloud: the registration's `jti` kept as a hash on the device's row, the hold judged last at the token endpoint |
| [0029](decisions/0029-a-database-that-cannot-serve.md) | PostgreSQL that cannot serve, and Redis that serves as a replica: 503 with no Retry-After, answered in one place |
| [0030](decisions/0030-an-outage-told-from-a-store-set-up-wrong.md) | An outage told from a store set up wrong: only an outage answers 503, each cause warned of once |
| [0031](decisions/0031-conversations.md) | The conversations that the devices ask for: one row each, kept before its room, which LiveKit dispatches the agent to, within the device's wait (Proposed) |
| [0032](decisions/0032-the-agent-process.md) | The agent process: LiveKit Agents' server, one process for each conversation, an engine behind a port, and an update that waits for the conversations (Proposed) |
| [0033](decisions/0033-the-cloud-s-own-engine-over-gemini-live.md) | The cloud's own engine over Gemini Live: both ways to find a speech, the goodbye as a tool, the echo without a key (Proposed) |
| [0034](decisions/0034-metering-and-the-daily-budget.md) | What the conversations take of their models, and the day's budget in dollars that every process shares (Proposed) |
| [0035](decisions/0035-the-assistant-acts-on-its-device.md) | The assistant acts on its device: what each device offers, read and kept; a gate for what the model gets; one generic call (Proposed) |

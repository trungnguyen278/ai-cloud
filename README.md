# ai-cloud

> **Status:** early. The `api` process serves ai-platform's app API 1.24, with 1.21's held devices, 1.22's limits on the requests that it relays to a device, 1.23's fields of a device by the version of its session and 1.24's `503` of a cloud that cannot serve: signing in, with Google and, in development, test people, and an account's identities, which a fresh sign-in links and removes, and its sessions, which end at once; homes with their owner and members, who manage the home's devices while the owner alone keeps its people (ai-platform's ADR-0028), and their invitations, whose links open a page at the cloud's public pages' address, which serves the files that let the app open them too; and a home's devices, which set-up registers into it, and which the owner and the members confirm while the cloud holds one for its home; every name of them by the API's rules of names, which it refuses in a request, keeps trimmed of the white space at their ends, cleans in what it did not check, and shows as every side does, and the cloud's word for a person for an account that signs in without a name. Devices get their access tokens from the cloud link 3.19's token endpoint, which holds a device that names another registration than the one that bound it, with `authorization_pending`, until a person of its home sets it up again or confirms it, and hold their sessions on its control channel, which they resume on whichever replica they reach again, a session older than both sides until its first quiet moment, when `bye` `newer_version` ends it for one of the newer version: their hello, which the app sees with whether they are connected, the `bye` of a device replaced, removed or gone with its home, and a device's `leave` of its home before its factory reset, which removes it as the app does; the updates each device reports, which the app sees with whether it must update, and its owner's choices of them, which a device that lost its data gets back; and `bye` `update_required` for a device below the lowest version of its kind and model, which an operator sets with `ai-cloud lowest` (`410 Gone` for an older major of the link); the release that each device's update channel offers it, from the channels' files that each replica reads, and the requests from the app of the owner and the members to install it, cancel it or change the device's automatic updates and channel, which the cloud relays to the device on whichever replica holds its session; and each device's Drop In setting, as it reports it, which the cloud gives back to none, and which the owner and the members turn on and off from the app, while the service's switch, off at first, allows Drop In; whether set-up is open on each device, as it reports it, and the requests from the app of the owner and the members that it open set-up, so that it can be given another network, which the cloud relays as it does an update request; and, where the deployment names a LiveKit server, the Drop Ins themselves: a person of the home drops in on a device that takes it, in a room that the cloud opens for that Drop In alone, with a token for each of the two, sound only, and the cloud answers once the device has joined, then ends it in each of the ways that the cloud link and the switch make, and when its person leaves the home or is removed from it, or the session that asked for it ends; and the Drop Ins' records, which the owner reads and deletes, one at a time or all those that have ended at once, and a member reads of their own, until `drop_in_retention`; and the conversations that the devices ask for, each in a room that the cloud opens with the agent dispatched to it, within less than the device waits for its answer, and ended in each of the ways that the cloud link makes ([ADR-0031](docs/decisions/0031-conversations.md)), and which the `agent` process holds, each in a process of its own: it finds the turns, tells the device of them, and answers, with Gemini Live, or, without a key for it, by saying back what it hears ([ADR-0032](docs/decisions/0032-the-agent-process.md), [ADR-0033](docs/decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)); what each turn takes of its models is counted, naming nobody, against one budget a day for the whole cloud, past which a conversation is refused, or ends, `limit_reached` ([ADR-0034](docs/decisions/0034-metering-and-the-daily-budget.md)); what one device can take of a replica, its connections and what it sends, is bounded, and what any request may bring, its head in the api's own HTTP protocol and its body in the app; the requests that the cloud relays to the devices, each update request, turning Drop In on, starting a Drop In and opening set-up, count against a rate for each account and one for each device, held to the app API's most, and past either get `429` before the device is asked (ai-platform's ADR-0034), while what the device was not asked counts for neither; and every rate refuses with `503` while Redis cannot count, as does every request that needs Redis or PostgreSQL while it cannot serve, out of reach, a replica, or full, while a store set up wrong, such as one that refuses the cloud's credentials or whose certificate does not verify, fails as the cloud's own error, `500`, which the server logs. The `worker` process relays the modules' domain events, such as a deleted home, and hands them to their consumers: a deleted home's devices are revoked, an ended Drop In's or conversation's room is closed, a deleted home's conversations are forgotten, and a removed device's at once, and the Drop Ins of a person who goes from a home, or of a session that ends, end. It sweeps what is past its time, whichever account or home it is of: the sessions left unused for `refresh_idle`, the expired invitations and challenges, the first answers past `idempotency_retention`, and the Drop Ins that no request waits for any more, that ended before their device joined, or whose device or room is gone, and the Drop Ins' records past `drop_in_retention`, and the conversations whose device or room is gone, or that ended more than `ended_retention` ago. Apple comes next. The [architecture](docs/architecture.md), the stack, the conversation pipeline, hosting, data and tokens, domain events, devices' registrations, their control channels, what one device can exhaust, how a session is resumed, the updates, their notices and requests, the worker's sweeps, the voice conversation's models, the hardened deployment, what a request may bring, Drop In in the cloud and its rooms, opening set-up, set-up in a session of an older minor, rates without Redis, held devices, a database that cannot serve, and an outage told from a store set up wrong are accepted, the conversations that the devices ask for proposed, and personal data and the law are still to decide ([dev log](docs/devlog/2026-12.md)).

The cloud side of the project's AI devices, the first of which is [ai-robot](https://github.com/trungnguyen278/ai-robot), a mobile robot with an expressive face that people talk to. A device handles its own body, screen and senses; the cloud is its AI, and runs what every device needs from it.

## What it does

The device ⇄ cloud link and its requirements are defined in [ai-platform](https://github.com/trungnguyen278/ai-platform) (`platform/protocols/cloud/`), with the decisions behind them.

- **Conversations.** It joins each conversation's LiveKit room as the agent, hears the user's turns, decides when they have finished, and answers with speech, in the language spoken to it (ai-platform ADR-0002).
- **Capabilities.** It drives what each device offers, such as a robot's expressions, scenes and motion, through the MCP tools the device declares, within the safety classes its owner allows (SEC-8, SEC-9).
- **Identity.** It knows each device's public key. A device that proves itself gets a token for its control channel, and a room for each conversation.
- **Set-up and ownership.** It accepts the registration that the owner's app relays during set-up, and binds the device to the owner's account.
- **Invitations.** It serves the page that an invitation's link opens in a browser, which opens the app, or says how to get it, at an address of its own, which the app's links are bound to.
- **Updates.** It tells devices of the releases that their channels offer, relays their owners' requests to install them, and refuses software too old to work with it.
- **Operations.** It sees each device's health and update state, without audio, images or conversations (OPS-1, PRIV-5).

## Repository layout

```
ai-cloud/
├── src/ai_cloud/  The package: shared, then the modules, then the process roles' entry points
├── config/        base.toml, and a file per environment
├── locales/       The texts that people read: a catalog per language, English the source
├── tests/         The tests, by package
├── tools/         What a person runs by hand: the live test of Google's real model
├── deploy/        Compose files: PostgreSQL and Redis for development, and production's
├── docs/          The architecture, decision records (ADRs) and the dev log
├── platform/      ai-platform, pinned: the protocols, and the decisions that span the repositories
└── .claude/       Task checklists for AI assistants (see AGENTS.md)
```

The code's layout is set in the [architecture](docs/architecture.md#repository-layout). The production deployment, its image and its tunnel are in [deploy/](deploy/README.md). Clone with `git clone --recurse-submodules`, or run `git submodule update --init` after a plain clone.

## Development

It needs [uv](https://docs.astral.sh/uv/), which installs the Python that `.python-version` names, Docker, running, for PostgreSQL and Redis, and Google Chrome, which some tests open the cloud's pages in. Its uv is the release that the [Dockerfile](Dockerfile)'s uv stage names, which CI runs too and a test checks: `uv self update <release>` moves an install made by uv's installer to it, and a package manager's install moves with that manager.

```sh
uv sync                                                    # the dependencies, as uv.lock has them
docker compose -f deploy/compose.development.yaml up -d    # PostgreSQL and Redis, on this machine only
cp .env.example .env                                       # then set AI_CLOUD_SIGNING_KEYS in it,
uv run ai-cloud signing-key                                # to a new key this prints
uv run --env-file .env ai-cloud migrate                    # the tables, at their newest migration
uv run --env-file .env ai-cloud api                        # then http://127.0.0.1:8000/health
uv run --env-file .env ai-cloud worker                     # the events and sweeps, in a terminal of its own
uv run --env-file .env ai-cloud agent                      # the conversations' agent, in another, once LiveKit runs
```

An operator sets the lowest version that a kind and model of device must run, and the lowest minor of the cloud link, with `ai-cloud lowest` and the deployment's database: `show`, `set-software KIND MODEL VERSION`, `clear-software KIND MODEL`, `set-link MAJOR.MINOR` and `clear-link MAJOR` ([ADR-0014](docs/decisions/0014-updates.md)). Each prints every lowest, and the sessions below a new one end within `[devices.link] check_interval`. A value that is not one is refused with exit status 2, and an error that names no value.

An operator allows Drop In on the whole service, or allows none, with `ai-cloud drop-in` and the deployment's database: `show`, `on` and `off`, each of which prints `{"on": …}` ([ADR-0020](docs/decisions/0020-drop-in.md)). The switch starts off; every replica reads it at each decision. While it is off, the app sees no device's Drop In and may change none, and the devices' own settings stand; turning it off ends every Drop In, `not_allowed`. The admin page's control, when it comes, turns the same switch.

A Drop In's sound goes through LiveKit, as a conversation's with the agent does. The development environment names the LiveKit server of this machine, `livekit-server --dev`, whose keys `.env.example` carries ([Running LiveKit locally](https://docs.livekit.io/transport/self-hosting/local/)); a deployment names its own in `[livekit]`, or none, and then offers no Drop In, whatever its switch, of which `ai-cloud drop-in on` warns ([ADR-0021](docs/decisions/0021-livekit-rooms.md)), and opens no conversation ([ADR-0031](docs/decisions/0031-conversations.md)). The agent registers with that server, and holds the conversations of the devices that ask for one, with the engine that `[conversation] engine` names: `gemini`, Gemini Live, once `AI_CLOUD_GEMINI_API_KEY` holds a key of the Gemini API ([ADR-0033](docs/decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)), or `echo`, which needs none and says back what it hears, as `gemini` does until it has its key. The tests of the cloud's client of LiveKit, and of the agent, start the server that `LIVEKIT_SERVER` names, or `livekit-server` on the PATH: without one they are skipped, but in CI, which runs one.

In the development environment, test people sign in without Google or Apple (the app API's Development). Devices set up against it reach it at `[devices] server`, this machine's api as the environment's file has it: a device elsewhere on the network takes only an `https://` address, which `config/local.toml` names (the set-up protocol's Limits). A deployment names its own there, or the cloud does not start; and its three names, of the api, of the devices and of the public pages, each the address of its paths only (ai-platform's ADR-0022): the api answers `400` to a request for another name, and `404` on one name to another's paths. In development, the three are the same, `127.0.0.1`, and none other, such as `localhost` or the Android emulator's `10.0.2.2`, as a deployment has one name for each. The emulator, or a phone on USB, reaches it after `adb reverse tcp:8000 tcp:8000`, as React Native's "Running On Device" (reactnative.dev, read 2026-12-22) recommends to reach its own server. A phone over Wi-Fi, or a physical iPhone, takes the machine's address on the network, which `config/local.toml` names, for the app and the pages, with `[api] host`.

The cloud tells devices of the releases that their update channels offer, and gives the app the address of their notes, from each channel's file at the address that `[updates.channels]` names, in `config/local.toml`, such as `stable = "https://…/v1/stable.json"`: none is named elsewhere, so a cloud that names none tells of no release, and its devices still read their files themselves ([ADR-0015](docs/decisions/0015-update-notices-and-requests.md)). Each replica reads them every `[updates] channel_check`.

The checks, as CI runs them. The tests start PostgreSQL and Redis in containers of their own:

```sh
uv run ruff check . && uv run ruff format --check .
uv run lint-imports                              # the layers between the packages
uv run pytest
```

The configuration is `config/base.toml`, then the environment's file in `config/environments/`, then an optional `config/local.toml` for one machine, which git ignores. Every value is required, and is checked when a process starts. The environment comes from `--environment` or `AI_CLOUD_ENVIRONMENT`. Secrets come from the environment, or from files a secret store mounts; [.env.example](.env.example) lists them.

## Documentation

- [docs/architecture.md](docs/architecture.md) — modules, processes, the conversation pipeline, the budget, data, deployment
- [docs/](docs/README.md) — the cloud's own decisions and its dev log
- [ai-platform](https://github.com/trungnguyen278/ai-platform) — the protocols, and the decisions that span the repositories
- [CONTRIBUTING.md](CONTRIBUTING.md) — branches, commits, documentation, secrets, licensing

## Related repositories

| Repository | What it is |
|---|---|
| [ai-robot](https://github.com/trungnguyen278/ai-robot) | The robot: hardware, software, face, firmware |
| [ai-platform](https://github.com/trungnguyen278/ai-platform) | What the repositories share: the protocols, and the decisions that span them |
| [ai-app](https://github.com/trungnguyen278/ai-app) | The owner's app: set-up, settings, remote control |

## License

Released under the [MIT License](LICENSE).

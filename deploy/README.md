# Deployment

The cloud runs on one machine that the owner has, under Docker Compose, and the outside world reaches it only through a Cloudflare Tunnel ([ADR-0004](../docs/decisions/0004-hosting.md)). No service publishes a port: cloudflared connects out to Cloudflare, and reaches the api over Compose's network.

- `compose.development.yaml`: PostgreSQL and Redis for a developer's machine (the [README](../README.md#development)).
- `compose.production.yaml`: the production deployment, which this page sets up.

## What runs

| Service | What it does | Networks | Check |
|---|---|---|---|
| `postgres` | PostgreSQL 18.7, its data in the volume `ai-cloud_postgres`. Errors logged without their DETAIL (`log_error_verbosity = terse`), as the cloud's own logs leave it out | `data` | `pg_isready` over TCP |
| `redis` | Redis 8.12, with a password, saving nothing to disk: it holds only what the cloud can lose ([ADR-0008](../docs/decisions/0008-data-and-tokens.md), [ADR-0009](../docs/decisions/0009-domain-events.md)) | `data` | `redis-cli ping` |
| `migrate` | Each module's tables at their newest migration; it runs, then exits | `data` | its exit status |
| `api` | The app API, the cloud link and the public pages, on port 8000 | `data`, `edge` | `ai-cloud health api` |
| `worker` | The modules' events and sweeps, which close the conversations' rooms at LiveKit | `data`, `edge` | `ai-cloud health worker` |
| `agent` | The conversations' agent ([ADR-0032](../docs/decisions/0032-the-agent-process.md)), which connects out to LiveKit, only with the profile `agent` | `data`, `edge` | `ai-cloud health agent` |
| `cloudflared` | The tunnel's connector, 2026.12.2, only with the profile `tunnel` | `edge` | `cloudflared tunnel ready` |

- **`data` is internal:** it reaches nothing outside, and cloudflared is not on it. `edge` goes out to the internet, for cloudflared, for LiveKit, which the api, the worker and the agent reach, and for what the api fetches.
- **The image** is the repository's [Dockerfile](../Dockerfile): one image for every role, which runs as a user of its own, with no capability and no new privilege: its code and configuration stay root's, so it changes neither.
- **Nothing can change its own files:** each service runs on a read-only file system, and writes only to a small `tmpfs` that runs no program, or to PostgreSQL's volume: the cloud's `/tmp`, PostgreSQL's `/run/postgresql` for its socket. Redis writes nothing ([ADR-0018](../docs/decisions/0018-deployment-hardening.md)).
- **Each image** is pinned by its version and its digest. Dependabot proposes each new release as a pull request once it is a week old ([.github/dependabot.yml](../.github/dependabot.yml)), but no new major of PostgreSQL or Redis, which is upgraded by hand.
- **`ai-cloud health api`** asks the api for `/health` as one of the names that it serves, since the api answers `400` to any other. **`ai-cloud health worker`** reads how old the worker's heartbeat is, a file in its `/tmp` that it renews while it runs: older than `[worker] heartbeat_timeout`, 30 s, fails it. **`ai-cloud health agent`** asks the agent's process, on its container's loopback, whether it is registered with LiveKit, which it is to be sent any conversation; and it says what the day took of the budget ([The model](#the-model)). Each exits with `1` when it fails.
- **Logs** stay with Docker, rotated: 100 MB a container, compressed (Docker's `local` driver).

## The names

They are the project's ([ai-platform's ADR-0022](https://github.com/trungnguyen278/ai-platform/blob/main/docs/decisions/0022-hostnames.md), decisions 1 and 6). The api serves each of its three names its own paths, and answers `400` to a name that it was not given.

| Name | Serves | Route in the tunnel |
|---|---|---|
| `orbitai.io.vn` | the public pages: `/join`, and the files that open the app | `http://api:8000` |
| `api.orbitai.io.vn` | the app API | `http://api:8000` |
| `device.orbitai.io.vn` | the cloud link | `http://api:8000` |
| `www.orbitai.io.vn` | a `301` to the bare domain | none: a redirect rule |
| `admin.orbitai.io.vn` | the admin page, behind Cloudflare Access | none until the admin page comes |

`deploy/local.toml` gives the cloud the three addresses, and the released app's identifier. The two files that open the app answer `404` until it also names the app's identities: `apple_team`, and `android_fingerprints` from Play Console.

## The tunnel's configuration

The tunnel is remotely managed, as Cloudflare recommends "for most use cases" (its [locally-managed tunnels](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/) page, 2026-04-17) and ADR-0022's decision 5 settles: its routes live in the owner's Cloudflare account, and its connector runs from a token. So this folder holds the connector's service, and this page the routes to set: that is ADR-0004's "tunnel's configuration, in `deploy/`". No file here holds the routes, nor the token.

## Setting it up

It needs Docker with Compose, a POSIX shell, and this repository cloned with its submodule (`git clone --recurse-submodules`). On Windows, that is Docker Desktop, and Git for Windows' Git Bash for the shell; keep the checkout in your user folder, such as `C:\Users\<you>\ai-cloud` (step 3 says why). Each command runs from the checkout's root.

1. **The configuration:** copy `deploy/local.toml.example` to `deploy/local.toml`, and `deploy/.env.example` to `deploy/.env`; git ignores both. The first holds the project's values; the second the profiles that Compose starts, `tunnel` among them, and no secret.
2. **The image:**

   ```sh
   docker compose -f deploy/compose.production.yaml build
   ```

3. **The secrets:**

   ```sh
   sh deploy/secrets.sh
   ```

   It writes each secret to a file of its own in `deploy/secrets/`, which git ignores: the passwords of PostgreSQL and Redis, random, the cloud's URLs of each, Redis's configuration, which holds its password off its command line, and the keys that sign the cloud's tokens, which the image of step 2 makes. Then it asks for the tunnel's token, which it does not show as you paste it: in Cloudflare's dashboard, **Networking** > **Tunnels**, the tunnel, its **Overview** tab, the **Tunnel token** card. "Anyone with access to the token will be able to run the tunnel" ([Tunnel permissions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/remote-tunnel-permissions/), 2026-12-03): a token kept anywhere else, such as a `.env` of an earlier set-up, is given here, then deleted from there.

   Last, it asks for LiveKit's key and secret, and for the Gemini API's key, below: skip them with Enter until the deployment has a LiveKit server, and a model.

   It prints only the names of the files it made, and keeps each file already there: run it again to give what was skipped with Enter. Each file is readable through Docker by the service that takes it, whatever its user, in a folder that only you may open. On Windows, the folder's permissions are what keeps other users out, and they come from where the checkout is:
   - Docker Desktop shows each file as readable by anyone ([docker/for-win#4824](https://github.com/docker/for-win/issues/4824), 2020-06-16);
   - the script's `chmod` changes no permission there: Git Bash mounts the drives with `noacl` (its `/etc/fstab`), with which it "ignores filesystem ACLs and only fakes a subset of permission bits based on the DOS readonly attribute" ([The Cygwin Mount Table](https://cygwin.com/cygwin-ug-net/using.html), 2026-12-23);
   - your user folder lets in only you, the system and administrators, where a drive's root, such as `D:\`, lets every user who signs in to the machine change what is in it (`icacls D:\` shows Authenticated Users with Modify).
4. **The routes,** in Cloudflare's dashboard ([Create a tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/), 2026-06-23): **Networking** > **Tunnels**, the tunnel, the **Routes** tab, **Add route**, **Published application**, once for each of the three names of the table above:
   - **Subdomain:** `api`, `device`, or nothing for the bare domain; **Domain:** `orbitai.io.vn`; **Path:** nothing;
   - **Service URL:** `http://api:8000`;
   - its origin's **HTTP Host Header** left empty, as it is at first: the api must see the name that the client asked for, which cloudflared passes on unless that header is set (cloudflared 2026.12.2, `ingress/origin_proxy.go`);
   - then **Add route**.
5. **The rest of ADR-0022's decision 6,** in Cloudflare and at the registrar: `www`'s proxied DNS record and its redirect rule (6.3); Always Use HTTPS, TLS 1.2 at least, and HSTS without preload (6.5); Bot Fight Mode off (6.6); the mail records of a domain that sends none, SPF `v=spf1 -all`, DMARC `v=DMARC1; p=reject; sp=reject; adkim=s; aspf=s` and `*._domainkey` TXT `v=DKIM1; p=` (6.7); and the domain kept, renewed automatically, locked against transfer, with two-factor sign-in at the registrar and on Cloudflare (6.8). Access (6.4) waits for the admin page, below, and the stores' values (6.9) go in `deploy/local.toml` once the app has them.
6. **Start it,** tunnel included, as `deploy/.env`'s `COMPOSE_PROFILES=tunnel` has it:

   ```sh
   docker compose -f deploy/compose.production.yaml up -d --wait
   ```

   `--wait` returns once every service is healthy, and `migrate` has run. Then `https://api.orbitai.io.vn/health` answers `{"status":"ok"}`, and the dashboard shows the tunnel healthy.

Without `tunnel` in `COMPOSE_PROFILES`, the cloud runs reached by nothing: as the tests of the deployment run it (CI's Deployment job).

## LiveKit

The conversations and the Drop Ins go through a project of LiveKit Cloud's, on its Build plan ([ADR-0004](../docs/decisions/0004-hosting.md), decision 3). Until the deployment names it, the cloud opens no conversation and offers no Drop In. To name it:

1. In `deploy/local.toml`, `[livekit]`: its two addresses, which are the project's one name by `wss://` and by `https://`.
2. In the project's settings, on LiveKit Cloud: **Agent observability** off. On, it has LiveKit Cloud keep each conversation's sound, log and transcript ([Agent observability](https://docs.livekit.io/testing/observability/insights/), 2026-12-30). The agent refuses to send any, whatever the project says; the project then asks for none either.
3. `sh deploy/secrets.sh`: its API key and secret, from the project's settings.
4. In `deploy/.env`, `COMPOSE_PROFILES=tunnel,agent`.
5. `docker compose -f deploy/compose.production.yaml up -d --wait --force-recreate api worker agent`, as the api and the worker read the addresses and the keys as they start.

- **An agent that is not healthy** says why in its log, `docker compose -f deploy/compose.production.yaml logs agent`. `WSServerHandshakeError` means that LiveKit refused it, or was not there: the address or the keys are wrong.
- **How many conversations at once:** `[agent] max_conversations`, for which its container has its memory and its CPUs ([ADR-0032](../docs/decisions/0032-the-agent-process.md) says what one takes): change them together. More agents share them, `up -d --scale agent=2`, or on more machines, as LiveKit sends each conversation to one that has room.

## The model

The agent answers with Gemini Live, by a key of the Gemini API ([ADR-0033](../docs/decisions/0033-the-cloud-s-own-engine-over-gemini-live.md)). Until the deployment has one, the agent says back what it hears, and says so: once in its log as it starts, `no model is configured`, and in each of its checks (`docker inspect`, `State.Health.Log`). To give it the key:

1. In [Google AI Studio](https://aistudio.google.com/apikey): **Create API key**, in a project without billing, which stays on the free tier ([ADR-0017](../docs/decisions/0017-voice-models.md), decision 7).
2. `rm -f deploy/secrets/gemini_api_key`, if there is one to replace, then `sh deploy/secrets.sh`, which asks for it.
3. `docker compose -f deploy/compose.production.yaml up -d --wait --force-recreate agent`, once its conversations ended, as Upgrading says: the agent reads the key as it starts.

`[conversation.gemini]` holds the model, its voice, its instructions and its waits, which `deploy/local.toml` can change; `[conversation] engine = "echo"` keeps the echo with a key there. A model of another name needs its prices too, `[conversation.prices]`.

**What it costs** is counted at each turn, against the day's budget for the whole cloud ([ADR-0034](../docs/decisions/0034-metering-and-the-daily-budget.md)). Past it, a device that asks for a conversation is told `limit_reached`, and those under way end so.

- **The day's use:** `docker compose -f deploy/compose.production.yaml exec agent ai-cloud health agent`, the agent's own check: what the day took and what is left, in dollars, and each model's tokens by kind. `estimated` marks the tokens of turns that were cut, which Google did not count and the cloud reckons, rather too many than too few. Each conversation needs $0.10 left to open (`[conversation.budget] hold`), so the day can have some left and refuse every one. The agent's log says how the day stands at the end of each conversation, `the day's use of the models`, and warns when the budget ends one; the api's, when it refuses one.
- **Choose the budget before the key is a paid one:** `[conversation.budget] daily`, in US dollars at Google's list prices, in `deploy/local.toml`; then recreate the api and the agent, which both read it as they start. As shipped it is 5. On the free tier nothing is charged, and it is counted all the same.
- **A day begins** at midnight in California, as Google's own do.
- **A second guard** for a paid key is Google's own spend cap, by the month, in AI Studio.
- **`the use of a conversation's models was not recorded`** in the agent's log means that PostgreSQL did not take it, even at the conversation's end: the line has its units, `lost`, which are in no total, and which nothing adds later. The day can take that much more than `daily`, some $0.30 for a conversation at most; Google's own figures, in AI Studio, have it.

## Upgrading

Stop the agent, once its conversations ended, then the api and the worker; migrate, then start the new version:

```sh
git pull --recurse-submodules
docker compose -f deploy/compose.production.yaml build
sh deploy/secrets.sh
docker compose -f deploy/compose.production.yaml stop agent
docker compose -f deploy/compose.production.yaml stop api worker
docker compose -f deploy/compose.production.yaml up -d --wait
```

- **The agent goes first, while the rest still serves:** `stop agent` has it take no conversation more, and returns once those under way ended by themselves, 15 minutes at the longest that a device holds one, or 16 when it ends what is left (`[agent] drain_timeout`); at once when there is none. The api and the worker carry the ends of those conversations meanwhile. A device that starts one while no agent takes it ends it by itself. To wait no more, `docker compose -f deploy/compose.production.yaml kill --signal SIGTERM agent`, from another terminal: told a second time, it ends them.
- **Why they stop first:** a migration must not run under the old processes. One that renames or removes what they still write could lose a write or deadlock with them (#57's review), and while a migration builds an index, writes to its table "will block until the index build is finished" ([PostgreSQL 18, CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)). `up -d` alone would not stop them before `migrate` runs: Compose recreates each service once those it depends on are done, and `migrate` comes first.
- **The secrets:** a new version may add one, which `deploy/secrets.sh` makes from the passwords already there, keeping the rest. `up -d` then makes again each service whose definition changed, the names of its secrets included, as Running it says below.
- **No going back:** `migrate` takes each module's migrations forward only. An earlier version does not start on a database that a later one migrated: its `migrate` fails on the revision that it does not know ("Can't locate revision identified by", Alembic 1.20.1's `alembic/script/base.py`, read 2026-12-25), and the api and the worker start only once it succeeds. The earlier code could not run there anyway: `accounts_0008`'s CHECK, for one, refuses the admin that the app API 1.17's handover makes of the old owner.
- **Meanwhile,** cloudflared answers `502` for the api, and devices connect again once it is back (the cloud link's Resuming a session).
- **cloudflared** updates itself never in a container (`--no-autoupdate`): Dependabot's pull requests move each image's version here, as above.
- **CI's Deployment job** upgrades from the version before, these same commands, over rows that it wrote with that version (`tests/deployment/`). It then makes every container again, as a restart of the machine would, checks that the rows are kept, that Redis lets in no client without its password, and that every service still runs a while later, never restarted, with no warning from the cloud in its logs.

## Running it

- **State:** `docker compose -f deploy/compose.production.yaml ps`.
- **Logs:** `docker compose -f deploy/compose.production.yaml logs api`, or another service's.
- **Stop:** `docker compose -f deploy/compose.production.yaml down` stops everything and keeps the data; with `--volumes`, it deletes the data too. It waits for the agent's conversations, as Upgrading says.
- **The tunnel alone:** `docker compose -f deploy/compose.production.yaml stop cloudflared` takes the cloud off the internet, and `start cloudflared` puts it back.
- **Each service restarts** when it exits, and when Docker starts, unless it was stopped by hand.
- **After any change to a secret,** `docker compose -f deploy/compose.production.yaml up -d --wait --force-recreate <services>`, naming each service that reads what changed. Each service reads its secrets as it starts, and Compose makes a container again only when its configuration's hash changes, which holds the names of its secrets, not their contents (compose's `internal/confighash` and `pkg/compose/reconcile.go`, read 2026-12-23): `up -d` alone keeps the old value running, such as a signing key removed after a leak.
- **A new password:** remove its file from `deploy/secrets/`, and run `sh deploy/secrets.sh` again, which makes it anew, and what holds it: its URL, and Redis's configuration. PostgreSQL keeps the password it was first started with: a new one is set in PostgreSQL too, before the cloud is recreated with it, with psql's `\password`, which asks for it twice; paste the new `deploy/secrets/postgres_password`:

  ```sh
  docker compose -f deploy/compose.production.yaml exec postgres psql --username ai_cloud --dbname ai_cloud --command '\password ai_cloud'
  ```

  It sends PostgreSQL the password hashed, where an `ALTER ROLE` that names it "might also be logged in the client's command history or the server log" ([PostgreSQL 18, ALTER ROLE](https://www.postgresql.org/docs/18/sql-alterrole.html); [psql](https://www.postgresql.org/docs/18/app-psql.html), `\password`, 2026-12-23). Then `up -d --wait --force-recreate migrate api worker agent`, as above, without `agent` where its profile is off.

## The admin page's place

The admin page comes later, from its own work, as a service of its own: named `admin`, in a profile of its own, on the `edge` network only. Its name gets Cloudflare Access before it gets a route, so that it is never public:

1. an Access application, self-hosted, for `admin.orbitai.io.vn`, with one Allow policy that names its people by e-mail (ADR-0022, decision 6.4);
2. then its route, as above, to the admin service, with the origin's Access check on: required, the team's name, the application's AUD tag (decision 6.2).

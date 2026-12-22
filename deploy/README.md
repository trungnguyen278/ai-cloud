# Deployment

The cloud runs on one machine that the owner has, under Docker Compose, and the outside world reaches it only through a Cloudflare Tunnel ([ADR-0004](../docs/decisions/0004-hosting.md)). No service publishes a port: cloudflared connects out to Cloudflare, and reaches the api over Compose's network.

- `compose.development.yaml`: PostgreSQL and Redis for a developer's machine (the [README](../README.md#development)).
- `compose.production.yaml`: the production deployment, which this page sets up.

## What runs

| Service | What it does | Networks | Check |
|---|---|---|---|
| `postgres` | PostgreSQL 18, its data in the volume `ai-cloud_postgres`. Errors logged without their DETAIL (`log_error_verbosity = terse`), as the cloud's own logs leave it out | `data` | `pg_isready` over TCP |
| `redis` | Redis 8, with a password, saving nothing to disk: it holds only what the cloud can lose ([ADR-0008](../docs/decisions/0008-data-and-tokens.md), [ADR-0009](../docs/decisions/0009-domain-events.md)) | `data` | `redis-cli ping` |
| `migrate` | Each module's tables at their newest migration; it runs, then exits | `data` | its exit status |
| `api` | The app API, the cloud link and the public pages, on port 8000 | `data`, `edge` | `ai-cloud health` |
| `worker` | The modules' events and sweeps | `data` | none: it serves nothing, and restarts when it exits |
| `cloudflared` | The tunnel's connector, 2026.12.2, only with the profile `tunnel` | `edge` | `cloudflared tunnel ready` |

- **`data` is internal:** it reaches nothing outside, and cloudflared is not on it. `edge` goes out to the internet, for cloudflared and for what the api fetches.
- **The image** is the repository's [Dockerfile](../Dockerfile): one image for every role, which runs as a user of its own, with no capability and no new privilege: its code and configuration stay root's, so it changes neither.
- **`ai-cloud health`** asks the api for `/health` as one of the names that it serves, since the api answers `400` to any other, and exits with `1` when it does not answer `200`.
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

It needs Docker with Compose, and this repository cloned with its submodule (`git clone --recurse-submodules`). Each command runs from the checkout's root.

1. **The configuration:** copy `deploy/local.toml.example` to `deploy/local.toml`, which git ignores. Its values are the project's.
2. **The image:**

   ```sh
   docker compose -f deploy/compose.production.yaml build
   ```

3. **The secrets:** copy `deploy/.env.example` to `deploy/.env`, which git ignores, and set:
   - `AI_CLOUD_POSTGRES_PASSWORD` and `AI_CLOUD_REDIS_PASSWORD`: each a new random hex string, which this prints:

     ```sh
     docker run --rm --entrypoint python ai-cloud -c "import secrets; print(secrets.token_hex(32))"
     ```

     The two URLs below them take them as they are. PostgreSQL keeps the password it was first started with: changing it later means changing it in PostgreSQL too.
   - `AI_CLOUD_SIGNING_KEYS`: what `docker run --rm ai-cloud signing-key` prints, in single quotes.
   - `TUNNEL_TOKEN`: the tunnel's token, from Cloudflare's dashboard: **Networking** > **Tunnels**, the tunnel, its **Overview** tab, the **Tunnel token** card. "Anyone with access to the token will be able to run the tunnel" ([Tunnel permissions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/remote-tunnel-permissions/), 2026-12-03): it stays in `deploy/.env` only. A token kept in the checkout's own `.env` moves here, and leaves that file.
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

With `COMPOSE_PROFILES` empty, the cloud runs without its tunnel, reached by nothing: as the tests of the deployment run it (CI's Deployment job).

## Upgrading

Stop the api and the worker, migrate, then start the new version:

```sh
git pull --recurse-submodules
docker compose -f deploy/compose.production.yaml build
docker compose -f deploy/compose.production.yaml stop api worker
docker compose -f deploy/compose.production.yaml up -d --wait
```

- **Why they stop first:** a migration must not run under the old processes. One that renames or removes what they still write could lose a write or deadlock with them (#57's review), and while a migration builds an index, writes to its table "will block until the index build is finished" ([PostgreSQL 18, CREATE INDEX](https://www.postgresql.org/docs/18/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)). `up -d` alone would not stop them before `migrate` runs: Compose recreates each service once those it depends on are done, and `migrate` comes first.
- **Meanwhile,** cloudflared answers `502` for the api, and devices connect again once it is back (the cloud link's Resuming a session).
- **cloudflared** is pinned, and updates itself never in a container (`--no-autoupdate`): a pull request moves its version here.

## Running it

- **State:** `docker compose -f deploy/compose.production.yaml ps`.
- **Logs:** `docker compose -f deploy/compose.production.yaml logs api`, or another service's.
- **Stop:** `docker compose -f deploy/compose.production.yaml down` stops everything and keeps the data; with `--volumes`, it deletes the data too.
- **The tunnel alone:** `docker compose -f deploy/compose.production.yaml stop cloudflared` takes the cloud off the internet, and `start cloudflared` puts it back.
- **Each service restarts** when it exits, and when Docker starts, unless it was stopped by hand.
- **After any change to `deploy/.env`,** `docker compose -f deploy/compose.production.yaml up -d --wait --force-recreate <services>`, naming each service that reads what changed. Compose writes a secret into a container when it starts it, and makes a container again only when its configuration's hash changes, which holds the names of its secrets, not their values (compose's `internal/confighash` and `pkg/compose/reconcile.go`, read 2026-12-23): `up -d` alone keeps the old value running, such as a signing key removed after a leak.

## The admin page's place

The admin page comes later, from its own work, as a service of its own: named `admin`, in a profile of its own, on the `edge` network only. Its name gets Cloudflare Access before it gets a route, so that it is never public:

1. an Access application, self-hosted, for `admin.orbitai.io.vn`, with one Allow policy that names its people by e-mail (ADR-0022, decision 6.4);
2. then its route, as above, to the admin service, with the origin's Access check on: required, the team's name, the application's AUD tag (decision 6.2).

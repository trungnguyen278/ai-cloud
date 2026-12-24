# 0018 — The deployment, hardened: read-only containers with file secrets, a worker's heartbeat, pinned images that Dependabot renews, and a CI job that upgrades over rows

- **Status:** Accepted, 2026-12-23: technical decisions delegated to the assistant by the coordinator's brief on findings 5 to 8 of the review of ai-cloud#66 and #67, which the coordinator checks in the pull request's review; with the review of #68's findings, the same day.
- **Date:** 2026-12-23
- **Amended by:** [ADR-0023](0023-one-uv.md), decision 6: uv's release, which the Dockerfile's uv stage pins, is CI's and a checkout's too. CI reads it from that stage's `FROM` line, and a test holds the uv that runs the tests to it.

## Context

- **The deployment** (`deploy/`, #66 and #67) runs the cloud on the owner's machine behind its Cloudflare Tunnel ([ADR-0004](0004-hosting.md)). The review of #66 and #67 found what it still lacked:
  - **finding 5:** its containers could change their own files, and its secrets came from `deploy/.env` through variables, beside values that are not secret;
  - **finding 6:** CI's Deployment job would pass a worker in a crash loop, as `up --wait` takes "running" for a service with no check (compose `dependency_wait.go`), and it reached the api neither as cloudflared does nor after an upgrade over data, nor pulled the tunnel's image;
  - **finding 7:** its images were named by tags that move, and nothing renewed them.
- **Compose 5.8.1** (read 2026-12-23):
  - it refuses a secret drawn from a variable in a read-only service, as it must write it into the container (`pkg/compose/secrets.go`);
  - a `file:` secret is a read-only bind mount of the host's file as it is, whose `uid`, `gid` and `mode` Compose ignores for a file ("Services top-level elements", docs.docker.com; `pkg/compose/create.go`, `buildContainerSecretMounts`);
  - Docker's own default mode for a secret is `0444`.
- **The images** (their configurations, read from their registries 2026-12-23):
  - Redis 8.12 runs as uid 999 and declares no volume;
  - Redis 8.12.2's entrypoint adds a `--loadmodule` for each module of the image when it starts `redis-server` (docker-library-redis v8.12.2, `alpine/docker-entrypoint.sh`); `redis-server` reads a configuration file named as its first argument, then the options after it, and refuses `requirepass` with no value (redis 8.12.2, `server.c`, `config.c`); and it writes its title over its command line once it has started (`set-proc-title yes`, `redis.conf`);
  - PostgreSQL 18.7 runs as uid 70, keeps its socket in `/run/postgresql`, which its entrypoint creates as root, and reads its password file as root;
  - cloudflared 2026.12.2 is distroless, as uid 65532.
- **Prior art:**
  - read-only roots: OWASP's Docker Security Cheat Sheet, rule 8, with `--tmpfs`; the CIS Docker Benchmark, item 5.13 of v1.8.0;
  - Cloudflare's own chart for a remotely managed tunnel runs it with `readOnlyRootFilesystem`, no privilege escalation and every capability dropped (cloudflare/helm-charts, `charts/cloudflare-tunnel-remote/values.yaml`, at 76f20fe);
  - a process that serves nothing proves it lives by a file it touches (Kubernetes, "Configure Liveness, Readiness and Startup Probes", `touch /tmp/healthy`), renewed every half of its timeout (systemd, `sd_watchdog_enabled(3)`);
  - Dependabot: FastAPI (uv and actions, a cooldown of 7 days, grouped) and getsentry/self-hosted (Compose and actions).
- **Dependabot** (dependabot-core at 1489b7b, and "Dependabot options reference", docs.github.com, 2026-12-23):
  - its Docker parser reads `FROM` lines only, neither `COPY --from=<image>` nor `# syntax=`;
  - its Compose parser matches `compose.production.yaml`, and skips an image without a version, such as `ai-cloud`;
  - it renews `docker`, `docker-compose`, `uv` and `github-actions`, each with `cooldown`, `ignore` and `groups`.

## Decision

1. **Every service runs on a read-only file system** (`read_only: true`), and writes only where it must:
   - the cloud's roles, Python's temporary directory, `/tmp`, a `tmpfs` of 64 MB: the worker's heartbeat;
   - PostgreSQL, its volume, and `/run/postgresql`, a `tmpfs` of 1 MB: its socket and its lock;
   - Redis, nothing: it saves nothing to disk ([ADR-0008](0008-data-and-tokens.md)), and its image declares no volume;
   - cloudflared, nothing, and as Cloudflare's chart runs it: every capability dropped, no new privilege.

   Each `tmpfs` is bounded, as Docker's default is half the host's memory, and runs no program (`noexec,nosuid,nodev`).
2. **Each secret is a file,** the URLs of the stores included, in `deploy/secrets/`, which git and the image's build ignore. Compose mounts each as a `file:` secret into the services that read it. `deploy/.env` keeps only Compose's profiles.
3. **The files' owner is the user who writes them,** with no `chown`:
   - each file is `0444`, Docker's own default for a secret, which each service reads whatever its user;
   - the directory is `0700`, which keeps every other user of the machine out.
4. **`deploy/secrets.sh` writes them,** a POSIX shell script, run on Windows in Git Bash:
   - the passwords, 32 random bytes from `/dev/urandom` as hex, which needs no escaping in a URL;
   - the URLs, from their passwords, and made anew with a new password;
   - the signing keys, from the cloud's image (`ai-cloud signing-key`), with no network;
   - the tunnel's token, from the terminal without echo, or from stdin, never from the command line.

   It keeps each file already there, writes each one whole or not at all, and prints only the files' names. On Windows, Docker Desktop shows each file as readable by anyone, and the folder's permissions are the protection (docker/for-win#4824): the checkout belongs in the user's own folder.
5. **The worker proves it lives by a heartbeat:**
   - it touches a file in Python's temporary directory as it starts, then every half of `[worker] heartbeat_timeout` (30 s), and removes it as it stops;
   - a worker that cannot write it fails as it starts;
   - `ai-cloud health worker`, its container's check, fails once the file is missing or older than that timeout;
   - `ai-cloud health` names the process that it checks, `api` or `worker`.
6. **Every image is pinned by its full version and its digest:** PostgreSQL, Redis and cloudflared in both compose files, Python and uv in the Dockerfile. uv becomes a stage of its own, which Dependabot sees. The Dockerfile names no `# syntax=` image, which Dependabot would not renew: it is built with BuildKit's own frontend.
7. **Dependabot renews the pins, the Python packages and CI's actions,** in one file:
   - each ecosystem once a week, as one pull request, and each release once it is 7 days old;
   - PostgreSQL's and Redis's majors are left out, as is Python's minor, which `.python-version` and the tests decide;
   - the uv lock and the actions rot as the images do, and FastAPI and Sentry cover them in the same file.
8. **CI's Deployment job proves the deployment as the owner runs it:**
   - **every image pulls,** the tunnel's too, again only when the registry limits the pulls;
   - **an upgrade over data:** the previous version's image migrates and writes rows (`tests/deployment/seed.sql`), then the version under test upgrades as `deploy/README.md` says;
   - **a restart:** every container is made again, and the rows are still there (`check.sql`);
   - **it keeps running:** 30 s later, each service is still running and healthy, never restarted, on a read-only root, no log says "Read-only file system", and the cloud's services, `migrate`, the api and the worker, have logged no record at `WARNING` or worse (`state.py`): a worker that cannot reach its stores logs so, while its heartbeat goes on (the review of #68);
   - **Redis's password:** Redis answers a client without it `NOAUTH`; the cloud would not notice it missing, as its client authenticates with `HELLO`, which any password passes for a user without one (`nopass`), as a mutant of #68 showed;
   - **cloudflared's route:** a container on the edge network reaches `http://api:8000` with each name that the tunnel sends as its `Host` (`edge.py`).
9. **Redis takes its password from a configuration file,** `redis_conf`, which `deploy/secrets.sh` derives from `redis_password` as it does the URLs (`requirepass` and the password):
   - the service's entrypoint is `redis-server` itself, with that file and the options that save nothing: no shell, no password on its command line, and none of the modules that the image's entrypoint would load;
   - its check still reads `redis_password`, which it gives `redis-cli` in its environment;
   - #67's shell put the password on `redis-server`'s command line, which any user of the host reads in `ps`; Redis wrote its title over it once started, so it showed only while Redis started;
   - a deployment upgrades with `sh deploy/secrets.sh`, which makes the missing file from the password kept, before `up -d`, which makes Redis again as its definition changed.

## Alternatives considered

| Alternative | Why not |
|---|---|
| Secrets drawn from `deploy/.env`'s variables, as before | Compose refuses them in a read-only service, and the file mixes secrets with values that are not |
| Files owned by each service's uid, `0400`, as the brief suggested | Root on the host for each change; a tie to each image's uid (999, 70, 65532, and PostgreSQL's root), which an image may change; wrong under user-namespace remapping and rootless Docker. Compose cannot set them for a file either |
| A volume for Redis's `/data` | Redis writes nothing there: the image declares no volume, and the cloud saves nothing in Redis |
| A writer in Python, through `uv run` | The host would need uv and the project's environment only to write six files; a POSIX shell is there, in Git Bash on Windows |
| An HTTP endpoint in the worker for its check | A server and a port in a process that serves nothing, for what a file proves |
| A heartbeat in Redis | Its check would fail with Redis, not with the worker, and read a secret for it |
| Tags without digests, or major tags | A tag moves: the same file would build another image, unreviewed |
| Renovate | A GitHub App to install under the owner's identity, where Dependabot is GitHub's own and covers each ecosystem here |
| Redis's password in an ACL file, hashed | It buys nothing while `redis_url`, beside it in the same folder, holds the password in clear |
| The image's entrypoint, given `redis-server` and the file | It loads each module of the image, RedisBloom, RediSearch, RedisJSON and RedisTimeSeries (redis 8.12.2, `modules/modules.yaml`), which the cloud uses none of |
| #67's shell, with `--requirepass` | The password on the command line while Redis starts |
| The upgrade test starting the previous version's api and worker too | The previous image lacks `health worker`, which the head's compose file runs: it migrates and writes rows, which is what the upgrade carries |

## Consequences

- Positive:
  - a process that is taken over cannot change the image's files, and finds no secret in its environment;
  - a crash loop, a worker that cannot reach its stores, a Redis without its password, a broken route, an upgrade that loses rows, a write that a read-only root refuses, and an image that no longer pulls each fail CI;
  - the same files build the same images, and each renewal is a pull request that CI checks.
- Negative / accepted trade-offs:
  - cloudflared's read-only root and dropped capabilities follow Cloudflare's chart, but CI never starts cloudflared, which needs a real token;
  - Windows protects the secrets by the folder's permissions only, as Git Bash's `chmod` changes none there (it mounts the drives with `noacl`): the checkout belongs in the user's folder, which `deploy/README.md` says, and which nothing checks;
  - PostgreSQL keeps the password it was first started with: a new one is set there too, with psql's `\password` (`deploy/README.md`);
  - a record at `WARNING` that a healthy start logs fails CI: it is a fault to fix, or a level to lower;
  - the upgrade test needs `seed.sql` and `check.sql` to move with each migration that changes what they write.
- Follow-up:
  - re-measure the Deployment job's time limit once it has run (`.github/workflows/ci.yml`);
  - on Windows, `deploy/secrets.sh` checks, or sets, the access list of `deploy/secrets/`: it needs tests on Windows, which CI does not run, and `icacls` names the accounts in the system's language.

## References

- Review of ai-cloud#66 and #67, findings 5 to 8; the coordinator's research on hardening, 2026-12-23.
- Compose 5.8.1, `pkg/compose/secrets.go`, `pkg/compose/create.go`, `pkg/compose/dependency_wait.go`; "Services top-level elements", "tmpfs mounts", docs.docker.com, 2026-12-23.
- OWASP Docker Security Cheat Sheet, rule 8; CIS Docker Benchmark v1.8.0, item 5.13, through Tenable's audit page.
- cloudflare/helm-charts at 76f20fe, `charts/cloudflare-tunnel-remote/values.yaml`.
- redis/docker-library-redis at v8.12.2, `alpine/docker-entrypoint.sh`; redis/redis at 8.12.2, `src/server.c`, `src/config.c`, `redis.conf`, `modules/modules.yaml`, read 2026-12-23.
- redis-py 8.1.0, `redis/asyncio/connection.py` (`HELLO`, `DEFAULT_RESP_VERSION`); "ACL", redis.io (`nopass`: "every password will work against this user"), 2026-12-23.
- "The Cygwin Mount Table", cygwin.com, and Git for Windows' `/etc/fstab`, 2026-12-23.
- Kubernetes, "Configure Liveness, Readiness and Startup Probes"; systemd, `sd_watchdog_enabled(3)`.
- dependabot-core at 1489b7b, `docker/lib/dependabot/docker/file_parser.rb` and `docker_compose`; "Dependabot options reference", docs.github.com, 2026-12-23.
- docker/for-win#4824 (2020-06-16).
- `deploy/README.md`, `deploy/compose.production.yaml`, `deploy/secrets.sh`, `.github/dependabot.yml`, `tests/deployment/`.

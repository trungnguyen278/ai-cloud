# 0023 — One release of uv: the image's, which CI reads and a test holds the tests to

- **Status:** Accepted, 2026-12-24: technical decisions delegated to the assistant by the coordinator's brief on one uv (ai-cloud#77), which the coordinator checks in the pull request's review; with the review of #77's findings, the same day.
- **Date:** 2026-12-24
- **Amends:** [ADR-0018](0018-deployment-hardening.md), decision 6: uv's release, which the Dockerfile's uv stage pins, is CI's and a checkout's too. CI reads it from that stage's `FROM` line, and a test holds the uv that runs the tests to it.

## Context

- **Three releases of uv:** ADR-0018's decision 6 pinned uv in the Dockerfile, `ghcr.io/astral-sh/uv:0.14.0` by its digest, a stage of its own that Dependabot renews. It left open the uv of CI and of a checkout:
  - CI's setup-uv, given no version, installs the latest release (its README, v10.4.2, read 2026-12-24);
  - a checkout keeps the release that it installed, 0.11.20 on the owner's machine on 2026-12-24.
- **The lock** is written by the uv that resolves it. uv keeps a lock that still satisfies the project (`ValidatedLock::Satisfies`, in uv-lock-operations' `lock.rs` at 0.14.0), and uv 0.14 refuses to lower a lock's revision without `--refresh` (uv 0.14.0's changelog, #23607).
- **uv names the binary that runs a command** in the variable `UV` (uv's "Environment variables", since 0.6.0).
- **Dependabot** renews the Dockerfile's `FROM` lines ([ADR-0018](0018-deployment-hardening.md), decision 7). It writes its uv locks with its own uv, 0.13.7 at dependabot-core's `main` (`uv/Dockerfile`, read 2026-12-24), which no setting here reaches. With a `required-version` that its uv does not meet, its every uv update fails with `tool_version_not_supported` (dependabot-core#13199, open, from `lock_file_error_handler.rb`); #14376, open, asks it to renew the setting. Its uv `file_fetcher.rb` does not fetch `uv.toml`.
- **GitHub** runs each `.yml` or `.yaml` file of `.github/workflows`, and a step that names no shell as `bash -e {0}` ("Workflow syntax"); `::error file=<name>::<message>` marks an error on a file ("Workflow commands"; docs.github.com, read 2026-12-24).

## Decision

1. **The Dockerfile's uv stage is the one source of uv's release:** its `FROM ghcr.io/astral-sh/uv:<release>@sha256:<digest>` line, the one place that Dependabot renews.
2. **CI reads it there:** a step of its own (`id: uv`) takes the release from that line, and fails with an error on the Dockerfile when it finds none; setup-uv installs that release as its `version`. A test runs that step on the Dockerfile, and on one without its uv stage, and holds every setup-uv step of every workflow to it.
3. **The tests hold the uv that runs them to it:** the binary that uv names in `UV`, or else the one on `PATH`. A checkout on another release fails its test, which names the binary that ran and the release to install; the README says how to move to it.
4. **Dependabot's weekly pull request of the images renews it:** it moves the `FROM` line, and with it CI's uv, in one change whose CI runs the new release. A checkout then fails its test until it installs that release.

## Alternatives considered

| Alternative | Why not |
|---|---|
| setup-uv with no version, as before | The latest release, which neither the image nor a checkout runs |
| uv's `required-version` in `pyproject.toml` | Dependabot's every uv update fails once its own uv does not meet it (dependabot-core#13199, open), and nothing renews it (#14376, open) |
| `required-version` in a `uv.toml` | It would hold only while Dependabot's uv `file_fetcher.rb` does not fetch `uv.toml`, an internal detail that may change |
| `.tool-versions`, which setup-uv reads too | Dependabot does not renew it: each uv release would fail Dependabot's pull request until the file is edited by hand |
| uv as a locked package, with setup-uv's `version-file: uv.lock` | Dependabot would renew it and the image's pin in two pull requests, each failing until both are taken |

## Consequences

- Positive:
  - CI, the image and a checkout run one release of uv, which one pull request of Dependabot's moves, and CI runs before it is merged;
  - the cloud's own runs write the lock with that release.
- Negative / accepted trade-offs:
  - a checkout fails one test until its uv moves, after each renewal too; an install by a package manager, such as WinGet's, moves only with that manager;
  - Dependabot still writes its locks with its own uv, which CI's `--locked` checks with the pinned one;
  - CI reads the tag, and the image is built by its digest: nothing checks that the two agree, which Dependabot moves together (the review of #77).
- Follow-up:
  - once dependabot-core#13199 and #14376 are both fixed, `required-version` could carry the release to every uv command; revisit then.

## References

- The coordinator's brief on one uv, ai-cloud#77 and its review, 2026-12-24.
- astral-sh/setup-uv v10.4.2, README (`version`), read 2026-12-24.
- uv 0.14.0: "Environment variables" (`UV`), docs.astral.sh; uv-lock-operations' `lock.rs` (`ValidatedLock::Satisfies`); its changelog, #23607; read 2026-12-24.
- dependabot-core at `main`, `uv/Dockerfile`, `uv/lib/dependabot/uv/file_fetcher.rb`, `lock_file_error_handler.rb`; issues #13199 and #14376; read 2026-12-24.
- "Workflow syntax for GitHub Actions" and "Workflow commands for GitHub Actions", docs.github.com, read 2026-12-24.
- `Dockerfile`, `.github/workflows/ci.yml`, `.github/dependabot.yml`, `tests/test_deploy.py`, `README.md`.

# The cloud's image: one for every process role (docs/decisions/0001-architecture.md), which
# its command names, such as `api`. Built as uv's guide builds a project in Docker
# (docs.astral.sh/uv/guides/integration/docker, and astral-sh/uv-docker-example's
# multistage.Dockerfile, read on 2026-12-23). deploy/README.md says how the deployment runs it.
#
# Each image it starts from is pinned by its full version and its digest, which Dependabot
# renews (.github/dependabot.yml, docs/decisions/0018-deployment-hardening.md). Dockerfile's
# own syntax is the builder's: an image named by `# syntax=` is one that Dependabot does not
# renew, which reads FROM lines only (dependabot-core's docker/file_parser.rb, 2026-12-23).

# uv's release, pinned as its guide asks: a stage of its own, which Dependabot sees. It is CI's
# and a checkout's too: CI reads it here, and a test holds the tests' own uv to it.
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# The Python of .python-version, which a test holds this to.
FROM python:3.14.11-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76 AS build
COPY --from=uv /uv /bin/uv
# Bytecode compiled once, here, rather than by each process as it starts; files copied out of
# the cache that the build mounts; no development dependencies; the image's own Python.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_DEV=1 UV_PYTHON_DOWNLOADS=0
WORKDIR /app
# The dependencies first, in a layer of their own, which a change of the cloud's code keeps.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project
# Then the cloud itself, as a checkout lays it out, so that it finds its configuration,
# catalogs and protocols where it looks by default. .dockerignore lets in only what it runs.
COPY . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked
# uv compiles the installed packages only: the cloud's own code is compiled too, checked
# against its source when imported.
RUN python -m compileall -q --invalidation-mode checked-hash src

FROM python:3.14.11-slim-trixie@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76
# A user of its own, as uv's example makes one; the files stay root's, so it changes none.
RUN groupadd --system --gid 999 ai-cloud \
    && useradd --system --gid 999 --uid 999 --no-create-home --shell /usr/sbin/nologin ai-cloud
COPY --from=build /app /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
USER ai-cloud
ENTRYPOINT ["ai-cloud"]

# SPDX-License-Identifier: MIT
"""The production deployment, as its files declare it (deploy/README.md): what the CI job that
starts it cannot see, such as a port that it opens or a secret that a role lacks."""

import importlib.util
import logging
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_cloud.entry import health
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import deep_merge, default_config_dir, load_config
from ai_cloud.shared.database import DATABASE_URL_ENV
from ai_cloud.shared.jose import SIGNING_KEYS_ENV
from ai_cloud.shared.logs import JsonFormatter
from ai_cloud.shared.redis import REDIS_URL_ENV
from ai_cloud.shared.secrets import FILE_SUFFIX

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
PRODUCTION = yaml.safe_load((DEPLOY / "compose.production.yaml").read_text(encoding="utf-8"))
DEVELOPMENT = yaml.safe_load((DEPLOY / "compose.development.yaml").read_text(encoding="utf-8"))
SERVICES: dict[str, Any] = PRODUCTION["services"]
# The cloud's own roles, and the secrets that each reads (entry/api.py, worker.py, migrate.py).
ROLES = {
    "api": {DATABASE_URL_ENV, REDIS_URL_ENV, SIGNING_KEYS_ENV},
    "worker": {DATABASE_URL_ENV, REDIS_URL_ENV},
    "migrate": {DATABASE_URL_ENV},
}
SECRETS = "/run/secrets/"
# An image by its full version, a suffix of its variant, and its digest.
PINNED = re.compile(r"[\w./-]+:\d+(\.\d+)+(-[\w.-]+)?@sha256:[0-9a-f]{64}")


def _seconds(duration: str) -> float:
    match = re.fullmatch(r"(\d+)s", duration)
    assert match, duration
    return float(match[1])


def _env_example() -> dict[str, str]:
    lines = (DEPLOY / ".env.example").read_text(encoding="utf-8").splitlines()
    pairs = [line.split("=", 1) for line in lines if line and not line.startswith("#")]
    return {name: value for name, value in pairs}


@pytest.mark.parametrize("store", ["postgres", "redis"])
def test_the_stores_are_the_images_that_the_tests_run(store: str) -> None:
    assert SERVICES[store]["image"] == DEVELOPMENT["services"][store]["image"]


def test_nothing_listens_outside_the_containers() -> None:
    for name, service in SERVICES.items():
        assert not {"ports", "network_mode"} & service.keys(), name


def test_the_stores_reach_nothing_outside() -> None:
    assert PRODUCTION["networks"]["data"] == {"internal": True}
    assert not PRODUCTION["networks"]["edge"]
    on = {name: service["networks"] for name, service in SERVICES.items()}
    assert on == {
        "postgres": ["data"],
        "redis": ["data"],
        "migrate": ["data"],
        "api": ["data", "edge"],
        "worker": ["data"],
        "cloudflared": ["edge"],
    }


@pytest.mark.parametrize("role", ROLES)
def test_each_role_has_the_secrets_it_reads_and_no_other(role: str) -> None:
    service = SERVICES[role]
    assert service["command"] == [role]
    files = {
        name.removesuffix(FILE_SUFFIX): value
        for name, value in service["environment"].items()
        if name.endswith(FILE_SUFFIX)
    }
    assert files.keys() == ROLES[role]
    assert {value.removeprefix(SECRETS) for value in files.values()} == set(service["secrets"])
    assert service["environment"]["AI_CLOUD_ENVIRONMENT"] == "production"


def test_each_secret_is_a_file_that_deploy_secrets_sh_writes() -> None:
    # The one source that a read-only service takes (compose's pkg/compose/secrets.go).
    assert PRODUCTION["secrets"] == {
        name: {"file": f"./secrets/{name}"} for name in PRODUCTION["secrets"]
    }
    used = {each for service in SERVICES.values() for each in service.get("secrets", [])}
    assert used == PRODUCTION["secrets"].keys()
    # deploy/.env holds no secret.
    assert _env_example().keys() == {"COMPOSE_PROFILES"}


def test_no_secret_reaches_git_or_the_image() -> None:
    for path in ("deploy/secrets/database_url", "deploy/.env", "deploy/local.toml"):
        ignored = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False)
        assert ignored.returncode == 0, path


def test_every_service_runs_read_only() -> None:
    for name, service in SERVICES.items():
        assert service.get("read_only") is True, name


def test_each_writes_only_to_a_bounded_tmpfs_that_runs_nothing() -> None:
    written = {
        name: [each.split(":", 1)[0] for each in service.get("tmpfs", [])]
        for name, service in SERVICES.items()
    }
    # The cloud's temporary directory, which holds the worker's heartbeat; PostgreSQL's
    # socket; its data, on its volume.
    assert written == {role: ["/tmp"] for role in ROLES} | {
        "postgres": ["/run/postgresql"],
        "redis": [],
        "cloudflared": [],
    }
    for name, service in SERVICES.items():
        for each in service.get("tmpfs", []):
            options = each.split(":", 1)[1].split(",")
            assert {"noexec", "nosuid", "nodev"} <= set(options), name
            assert [option for option in options if re.fullmatch(r"size=\d+m", option)], name


def test_postgres_logs_errors_without_their_detail() -> None:
    assert SERVICES["postgres"]["command"] == ["postgres", "-c", "log_error_verbosity=terse"]


def test_redis_s_password_is_on_no_command_line() -> None:
    redis = SERVICES["redis"]
    # redis-server itself, reading its configuration, which deploy/secrets.sh writes: no
    # shell, and no module that the image's entrypoint would load.
    assert redis["entrypoint"] == [
        "redis-server",
        f"{SECRETS}redis_conf",
        "--save",
        "",
        "--appendonly",
        "no",
    ]
    assert "command" not in redis
    assert redis["secrets"] == ["redis_conf", "redis_password"]
    # Its check gives redis-cli the password in its environment.
    check = redis["healthcheck"]["test"]
    assert check[0] == "CMD-SHELL"
    assert check[1].startswith('REDISCLI_AUTH="$$(cat /run/secrets/redis_password)" redis-cli ')


def test_what_serves_restarts_and_migrate_runs_once() -> None:
    restarts = {name: service["restart"] for name, service in SERVICES.items()}
    assert restarts == {name: "unless-stopped" for name in SERVICES} | {"migrate": "no"}
    for role in ("api", "worker"):
        assert SERVICES[role]["depends_on"]["migrate"] == {
            "condition": "service_completed_successfully"
        }


def test_the_api_and_the_worker_each_have_their_check() -> None:
    checked = {
        name: service["healthcheck"]["test"]
        for name, service in SERVICES.items()
        if name in ROLES and "healthcheck" in service
    }
    assert checked == {role: ["CMD", "ai-cloud", "health", role] for role in health.CHECKS}


def test_the_api_check_outlasts_its_own_wait() -> None:
    base = tomllib.loads((ROOT / "config" / "base.toml").read_text(encoding="utf-8"))
    assert _seconds(SERVICES["api"]["healthcheck"]["timeout"]) > base["api"]["health_timeout"]


def test_the_tunnel_starts_only_with_its_profile() -> None:
    assert SERVICES["cloudflared"]["profiles"] == ["tunnel"]
    assert _env_example()["COMPOSE_PROFILES"] == "tunnel"
    assert not [
        name
        for name, service in SERVICES.items()
        if name != "cloudflared" and "profiles" in service
    ]


def test_the_cloud_reads_the_deployments_local_toml() -> None:
    target = "/app/" + (default_config_dir() / "local.toml").relative_to(ROOT).as_posix()
    for role in ROLES:
        assert SERVICES[role]["configs"] == [{"source": "local_toml", "target": target}]
    assert PRODUCTION["configs"]["local_toml"] == {"file": "./local.toml"}
    # The checkout lands at /app, which the image keeps: the cloud finds its configuration
    # beside its code (shared/config.py).
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY . /app\n" in dockerfile
    assert "COPY --from=build /app /app\n" in dockerfile


def test_the_example_local_toml_completes_production(tmp_path: Path) -> None:
    # This checkout's configuration, without this machine's local.toml.
    config_dir = Path(shutil.copytree(default_config_dir(), tmp_path / "config"))
    (config_dir / "local.toml").unlink(missing_ok=True)
    example = tomllib.loads((DEPLOY / "local.toml.example").read_text(encoding="utf-8"))
    CloudSettings.from_config(deep_merge(load_config("production", config_dir), example))


def test_the_routes_and_the_probe_reach_the_port_that_the_api_listens_on(tmp_path: Path) -> None:
    config_dir = Path(shutil.copytree(default_config_dir(), tmp_path / "config"))
    (config_dir / "local.toml").unlink(missing_ok=True)
    example = tomllib.loads((DEPLOY / "local.toml.example").read_text(encoding="utf-8"))
    settings = CloudSettings.from_config(deep_merge(load_config("production", config_dir), example))
    route = f"http://api:{settings.api.port}"
    readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # Each hostname's route in Cloudflare's dashboard, and the step that sets them.
    assert set(re.findall(r"http://api:\d+", readme)) == {route}
    assert readme.count(f"`{route}`") == 4
    # The CI job's probe, sent as cloudflared sends it, over the edge network.
    assert f"ai-cloud - {route} <" in workflow


def _from_lines() -> list[list[str]]:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    return [line.split()[1:] for line in dockerfile.splitlines() if line.startswith("FROM ")]


def test_ci_fails_on_a_record_of_the_cloud_s_at_warning_or_worse() -> None:
    spec = importlib.util.spec_from_file_location("state", ROOT / "tests/deployment/state.py")
    assert spec and spec.loader
    state = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(state)
    # Each service of the cloud's, as CI's Deployment job reads it.
    assert set(state.CLOUD) == set(ROLES) == {"migrate", "api", "worker"}

    def record(level: int, message: str) -> str:
        made = logging.makeLogRecord({"levelno": level, "levelname": logging.getLevelName(level)})
        made.msg, made.name, made.reason = message, "ai_cloud.test", "a field"
        return JsonFormatter().format(made)

    log = "\n".join(
        [
            record(logging.DEBUG, "a step"),
            record(logging.INFO, "started"),
            "Starting Redis Server",
            "[1, 2]",
            '{"status": "ok"}',
            record(logging.WARNING, "a consumer failed: it tries again"),
            record(logging.ERROR, "an event is put aside as a dead letter"),
            record(logging.CRITICAL, "it stops"),
        ]
    )
    assert state.warnings("worker", log) == [
        "worker logged WARNING: a consumer failed: it tries again",
        "worker logged ERROR: an event is put aside as a dead letter",
        "worker logged CRITICAL: it stops",
    ]
    assert state.warnings("api", record(logging.INFO, "started")) == []


def test_the_image_runs_the_python_that_the_checkout_names() -> None:
    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    pythons = [image for image, *_ in _from_lines() if image.startswith("python:")]
    # The build's and the image's own, one Python.
    assert len(pythons) == 2
    assert len(set(pythons)) == 1
    assert pythons[0].startswith(f"python:{version}.")
    assert pythons[0].split("@")[0].endswith("-slim-trixie")


def test_every_image_is_pinned_by_its_version_and_digest() -> None:
    built = {"ai-cloud"}
    images = [
        service["image"]
        for compose in (PRODUCTION, DEVELOPMENT)
        for service in compose["services"].values()
        if service["image"] not in built
    ]
    images += [image for image, *_ in _from_lines()]
    # Production's three, development's two, and the Dockerfile's three FROM lines.
    assert len(images) == 8
    for image in images:
        assert PINNED.fullmatch(image), image


def test_the_dockerfile_names_its_images_only_where_dependabot_reads_them() -> None:
    # Dependabot reads FROM lines only (dependabot-core's docker/file_parser.rb): an image
    # copied from by name, or a frontend named by `# syntax=`, would go unrenewed.
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = {words[2] for words in _from_lines() if len(words) == 3 and words[1] == "AS"}
    assert set(re.findall(r"--from=(\S+)", dockerfile)) <= stages
    assert not re.search(r"^# *syntax *=", dockerfile, flags=re.MULTILINE | re.IGNORECASE)


def test_dependabot_renews_every_pin() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    updates = {(each["package-ecosystem"], each["directory"]): each for each in config["updates"]}
    assert updates.keys() == {
        ("docker-compose", "/deploy"),
        ("docker", "/"),
        ("uv", "/"),
        ("github-actions", "/"),
    }
    for each in updates.values():
        assert each["cooldown"]["default-days"] >= 1
    majors = {
        ignored["dependency-name"]
        for ignored in updates[("docker-compose", "/deploy")]["ignore"]
        if "version-update:semver-major" in ignored["update-types"]
    }
    assert majors == {"postgres", "redis"}


def test_the_image_takes_in_only_what_it_runs() -> None:
    rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [rule for rule in rules if rule and not rule.startswith("#")]
    assert rules[0] == "*"
    kept_out = (".env", "local.toml", "secrets")
    assert not [rule for rule in rules if any(each in rule for each in kept_out)]

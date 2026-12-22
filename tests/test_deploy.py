# SPDX-License-Identifier: MIT
"""The production deployment, as its files declare it (deploy/README.md): what the CI job that
starts it cannot see, such as a port that it opens or a secret that a role lacks."""

import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import deep_merge, default_config_dir, load_config
from ai_cloud.shared.database import DATABASE_URL_ENV
from ai_cloud.shared.jose import SIGNING_KEYS_ENV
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


def test_each_secret_comes_from_deploy_env() -> None:
    example = _env_example()
    sources = {secret["environment"] for secret in PRODUCTION["secrets"].values()}
    assert example.keys() == sources | {"COMPOSE_PROFILES"}
    used = {each for service in SERVICES.values() for each in service.get("secrets", [])}
    assert used == PRODUCTION["secrets"].keys()


def test_a_service_that_takes_a_secret_can_be_given_it() -> None:
    # Compose copies a secret drawn from a variable into the container, and refuses to in a
    # read-only one (compose's pkg/compose/secrets.go, read 2026-12-23).
    for name, service in SERVICES.items():
        if service.get("secrets"):
            assert not service.get("read_only"), name


def test_the_urls_name_the_stores_as_compose_does() -> None:
    example = _env_example()
    postgres = SERVICES["postgres"]["environment"]
    user, database = postgres["POSTGRES_USER"], postgres["POSTGRES_DB"]
    assert example["AI_CLOUD_DATABASE_URL"] == (
        f"postgresql://{user}:${{AI_CLOUD_POSTGRES_PASSWORD}}@postgres:5432/{database}"
    )
    assert example["AI_CLOUD_REDIS_URL"] == "redis://:${AI_CLOUD_REDIS_PASSWORD}@redis:6379/0"


def test_postgres_logs_errors_without_their_detail() -> None:
    assert SERVICES["postgres"]["command"] == ["postgres", "-c", "log_error_verbosity=terse"]


def test_redis_refuses_to_start_without_its_password() -> None:
    command = SERVICES["redis"]["command"][-1]
    assert '[ -n "$$password" ] ||' in command
    assert command.endswith(
        'exec redis-server --requirepass "$$password" --save "" --appendonly no'
    )


def test_what_serves_restarts_and_migrate_runs_once() -> None:
    restarts = {name: service["restart"] for name, service in SERVICES.items()}
    assert restarts == {name: "unless-stopped" for name in SERVICES} | {"migrate": "no"}
    for role in ("api", "worker"):
        assert SERVICES[role]["depends_on"]["migrate"] == {
            "condition": "service_completed_successfully"
        }


def test_the_api_check_outlasts_its_own_wait() -> None:
    [_, command, role] = SERVICES["api"]["healthcheck"]["test"]
    assert (command, role) == ("ai-cloud", "health")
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


def test_the_image_runs_the_python_that_the_checkout_names() -> None:
    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    images = re.findall(r"^FROM (\S+)", dockerfile, flags=re.MULTILINE)
    assert images == [f"python:{version}-slim-trixie"] * 2


def test_the_image_takes_in_only_what_it_runs() -> None:
    rules = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [rule for rule in rules if rule and not rule.startswith("#")]
    assert rules[0] == "*"
    assert not [rule for rule in rules if ".env" in rule or "local.toml" in rule]

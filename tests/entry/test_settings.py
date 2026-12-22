# SPDX-License-Identifier: MIT
import re
import shutil
from pathlib import Path

import pytest

from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import (
    ConfigError,
    available_environments,
    deep_merge,
    default_config_dir,
    load_config,
)

ENVIRONMENTS = available_environments(default_config_dir())
# What a deployment gives in its own local.toml: values for one deployment are never committed
# (AGENTS.md). Production's names (ADR-0022, decision 5): the public pages', the app's, and the
# one that its devices reach it at; and the app that its pages open.
DEPLOYMENTS = {
    "production": {
        "app_api": {"address": "https://api.cloud.example"},
        "accounts": {"join": {"address": "https://cloud.example", "app_id": "com.example.app"}},
        "devices": {"server": "https://device.cloud.example"},
    }
}


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """This checkout's configuration, without this machine's local.toml."""
    copied = Path(shutil.copytree(default_config_dir(), tmp_path / "config"))
    (copied / "local.toml").unlink(missing_ok=True)
    return copied


def test_the_environments_are_there() -> None:
    assert ENVIRONMENTS == ["development", "production"]


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_every_environment_is_complete(environment: str, config_dir: Path) -> None:
    config = deep_merge(load_config(environment, config_dir), DEPLOYMENTS.get(environment, {}))
    CloudSettings.from_config(config)


@pytest.mark.parametrize(
    "name",
    ["app_api.address", "accounts.join.address", "accounts.join.app_id", "devices.server"],
)
def test_production_needs_its_own_names(config_dir: Path, name: str) -> None:
    # Otherwise it would serve, and give devices and invitations, the names of a developer's
    # machine, and open the development app.
    *tables, key = name.split(".")
    config = deep_merge(load_config("production", config_dir), DEPLOYMENTS["production"])
    table = config
    for each in tables:
        table = table[each]
    del table[key]
    with pytest.raises(ConfigError, match=re.escape(name)):
        CloudSettings.from_config(config)

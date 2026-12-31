# SPDX-License-Identifier: MIT
import re
import shutil
from pathlib import Path
from typing import Any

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


@pytest.mark.parametrize("proxy", ["127.0.0.1", "::1", "172.16.0.0/12", "fd00::/8"])
def test_a_proxy_is_an_address_or_a_network(make_settings: Any, proxy: str) -> None:
    assert make_settings(api={"forwarded_allow_ips": [proxy]}).api.forwarded_allow_ips == [proxy]


# What uvicorn would keep as a name that no peer has: a network with host bits, a name, its
# "*" among others, nothing, and a prefix too long.
@pytest.mark.parametrize("proxy", ["172.16.0.1/12", "cloudflared", "*", "", "10.0.0.0/33"])
def test_a_proxy_that_uvicorn_could_not_match_is_refused(make_settings: Any, proxy: str) -> None:
    with pytest.raises(ConfigError) as error:
        make_settings(api={"forwarded_allow_ips": ["::1", proxy]})
    assert str(error.value) == (
        "api.forwarded_allow_ips.1: Value error, must be an IP address, or a network without "
        "host bits"
    )


@pytest.mark.parametrize("seconds", [0, -1])
def test_the_health_check_waits_for_some_time(make_settings: Any, seconds: float) -> None:
    with pytest.raises(ConfigError) as error:
        make_settings(api={"health_timeout": seconds})
    assert str(error.value) == "api.health_timeout: Input should be greater than 0"


@pytest.mark.parametrize("name", ["max_request_target", "max_request_head", "max_request_fields"])
def test_a_request_may_hold_something(make_settings: Any, name: str) -> None:
    with pytest.raises(ConfigError) as error:
        make_settings(api={name: 0})
    assert str(error.value) == f"api.{name}: Input should be greater than or equal to 1"


def test_a_request_s_target_fits_in_its_head(make_settings: Any) -> None:
    head = make_settings().api.max_request_head
    assert make_settings(api={"max_request_target": head - 1}).api.max_request_target == head - 1
    with pytest.raises(ConfigError) as error:
        make_settings(api={"max_request_target": head})
    assert str(error.value) == (
        "api: Value error, max_request_target must be less than max_request_head"
    )


@pytest.mark.parametrize("seconds", [0, -1])
def test_the_worker_s_heartbeat_lasts_some_time(make_settings: Any, seconds: float) -> None:
    with pytest.raises(ConfigError) as error:
        make_settings(worker={"heartbeat_timeout": seconds})
    assert str(error.value) == "worker.heartbeat_timeout: Input should be greater than 0"


@pytest.mark.parametrize("seconds", [3, 2])
def test_a_drop_in_is_abandoned_only_after_its_request_ends(
    make_settings: Any, seconds: float
) -> None:
    """A request waits device_answer_timeout for the device, and ends the Drop In then: the
    sweep is for a replica that stopped (config/base.toml, [drop_ins])."""
    changes = {"devices": {"device_answer_timeout": 3}}
    with pytest.raises(ConfigError, match="abandoned_after must be longer than"):
        make_settings(drop_ins={"abandoned_after": seconds}, **changes)
    settings = make_settings(drop_ins={"abandoned_after": 3.5}, **changes)
    assert settings.drop_ins.abandoned_after == 3.5


@pytest.mark.parametrize("seconds", [5, 4])
def test_a_conversation_opens_within_its_opening_time(make_settings: Any, seconds: float) -> None:
    """An opening takes open_timeout at most: the orphans sweep leaves a younger conversation
    alone (config/base.toml, [conversation])."""
    with pytest.raises(ConfigError, match="opening_time must be longer than open_timeout"):
        make_settings(conversation={"open_timeout": 5, "opening_time": seconds})
    settings = make_settings(conversation={"open_timeout": 5, "opening_time": 5.5})
    assert settings.conversation.opening_time == 5.5


def test_no_process_waits_for_a_conversation_that_the_agent_would_not_take(
    make_settings: Any,
) -> None:
    settings = make_settings(agent={"max_conversations": 3, "idle_processes": 3})
    assert settings.agent.idle_processes == 3
    with pytest.raises(ConfigError, match="idle_processes must not be more than"):
        make_settings(agent={"max_conversations": 3, "idle_processes": 4})


def test_a_conversation_has_the_time_to_say_that_it_ended(make_settings: Any) -> None:
    """LiveKit Agents waits 15 seconds before it cancels a conversation whose process is told
    to stop (ipc/job_proc_lazy_main.py, 1.9.7), and Docker kills the process past
    stop_grace_period, which holds stop_timeout: between them, the conversation keeps its end,
    closes its engine and keeps what its models took last."""
    talk = {"write_timeout": 3, "engine_timeout": 2}
    settings = make_settings(agent={"stop_timeout": 23.5}, conversation=talk)
    assert settings.agent.stop_timeout == 23.5
    with pytest.raises(ConfigError, match=r"agent\.stop_timeout must be longer than"):
        make_settings(agent={"stop_timeout": 23}, conversation=talk)


def test_no_transaction_is_cut_as_it_waits_for_a_connection_and_redis(make_settings: Any) -> None:
    """The start of a Drop In reads the device's presence in Redis, over a second connection to
    PostgreSQL, while its transaction holds the service's switch."""
    waits = {"pool_timeout": 3, "connect_timeout": 2}
    redis = {"connect_timeout": 1, "timeout": 6}
    settings = make_settings(database=waits | {"idle_in_transaction_timeout": 10.5}, redis=redis)
    assert settings.database.idle_in_transaction_timeout == 10.5
    for longest in (waits, {"pool_timeout": 2, "connect_timeout": 3}):
        with pytest.raises(
            ConfigError, match=r"idle_in_transaction_timeout must be longer than"
        ) as error:
            make_settings(database=longest | {"idle_in_transaction_timeout": 10}, redis=redis)
        for name in (
            "database.pool_timeout",
            "database.connect_timeout",
            "redis.connect_timeout",
            "redis.timeout",
        ):
            assert name in str(error.value)


@pytest.mark.parametrize("target", [25000, 30000])
def test_a_session_of_gemini_forgets_down_to_less_than_it_holds(
    make_settings: Any, target: int
) -> None:
    """Google: a sliding window's target is to be less than what triggers it."""
    context = {"context_trigger": 25000, "context_target": 24999}
    make_settings(conversation={"gemini": context})
    with pytest.raises(ConfigError, match="context_target must be less than context_trigger"):
        make_settings(conversation={"gemini": context | {"context_target": target}})


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "../etc", "/etc/localtime"])
def test_a_day_begins_in_a_zone_that_the_cloud_knows(make_settings: Any, zone: str) -> None:
    budget = make_settings(conversation={"budget": {"zone": "UTC"}}).conversation.budget
    assert budget.zone == "UTC"
    with pytest.raises(ConfigError, match=r"conversation\.budget\.zone: .* a time zone"):
        make_settings(conversation={"budget": {"zone": zone}})


def test_a_day_has_room_for_a_conversation(make_settings: Any) -> None:
    make_settings(conversation={"budget": {"daily": 0.1, "hold": 0.1}})
    with pytest.raises(ConfigError, match="daily must be hold at least"):
        make_settings(conversation={"budget": {"daily": 0.09, "hold": 0.1}})


@pytest.mark.parametrize("name", ["model", "transcriber"])
def test_each_model_has_a_price(make_settings: Any, name: str) -> None:
    """What one without a price takes would count for nothing, and no budget would end it."""
    with pytest.raises(ConfigError, match=rf"a table of gemini\.{name}'s name"):
        make_settings(conversation={"gemini": {name: "gemini-5-live"}})
    price = {"input_text": 1, "input_audio": 1, "output_text": 1, "output_audio": 1}
    settings = make_settings(
        conversation={"gemini": {name: "gemini-5-live"}, "prices": {"gemini-5-live": price}}
    )
    assert settings.conversation.prices["gemini-5-live"].input_text == 1


@pytest.mark.parametrize("dearer", ["input_text", "input_audio"])
def test_a_hold_pays_for_all_that_a_session_can_hold(make_settings: Any, dearer: str) -> None:
    """Or a day could take more than daily: a turn costs all that its session holds."""
    price = {"input_text": 1, "input_audio": 1, "output_text": 0, "output_audio": 0, dearer: 4}

    def conversation(hold: float) -> dict[str, Any]:
        gemini = {"model": "gemini-5-live", "context_trigger": 25000}
        return {"gemini": gemini, "prices": {"gemini-5-live": price}, "budget": {"hold": hold}}

    assert make_settings(conversation=conversation(0.1)).conversation.budget.hold == 0.1
    with pytest.raises(ConfigError, match=r"hold must pay for gemini\.context_trigger tokens"):
        make_settings(conversation=conversation(0.099))

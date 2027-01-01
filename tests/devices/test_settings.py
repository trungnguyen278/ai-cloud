# SPDX-License-Identifier: MIT
"""The devices' table of the configuration: what the cloud answers stays within what the app
API's schema allows, and how long it waits for a device, and how many requests it relays to
one, within the app API's limits."""

import math
from typing import Any

import pytest

from ai_cloud.devices.settings import DevicesSettings, LinkSettings
from ai_cloud.shared.config import ConfigError


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"server": "cloud.example"}, "devices.server"),
        ({"server": "ftp://cloud.example"}, "devices.server"),
        ({"server": "https://"}, "devices.server"),
        ({"server": "https://my_cloud.example/"}, "devices.server"),
        ({"server": "https://user@cloud.example"}, "devices.server"),
        ({"server": "https://" + "a" * 2041}, "devices.server"),
        ({"challenge_lifetime": 0}, "devices.challenge_lifetime"),
        ({"challenge_lifetime": 3601}, "devices.challenge_lifetime"),
        ({"devices_per_home": 0}, "devices.devices_per_home"),
        ({"device_answer_timeout": 0}, "devices.device_answer_timeout"),
        # Past the app API's limit, 10 s at most (its README, Limits), by the least a float can.
        ({"device_answer_timeout": math.nextafter(10, math.inf)}, "devices.device_answer_timeout"),
        # Past the app API's most for device_relay_rate, 30 at once, then 100 an hour (its
        # README, Limits), by one request or the least a float can.
        ({"device_relay_rate": {"limit": 31, "period": 1116}}, "takes 30 at once at most"),
        (
            {"device_relay_rate": {"limit": 30, "period": math.nextafter(1080, 0)}},
            "takes 100 an hour at most",
        ),
        (
            {"device_relay_rate": {"limit": 1, "period": math.nextafter(36, 0)}},
            "takes 100 an hour at most",
        ),
        ({"relay_rate": {"limit": 0, "period": 60}}, "devices.relay_rate.limit"),
        ({"link": {"resume_window": 0}}, "devices.link.resume_window"),
        ({"link": {"replay": 0}}, "devices.link.replay"),
        ({"link": {"takeover_timeout": 0}}, "devices.link.takeover_timeout"),
        ({"link": {"takeover_timeout": 5}}, "takeover_timeout must be shorter than hello_timeout"),
        ({"link": {"presence_ttl": 20}}, "presence_ttl must be longer than check_interval"),
        ({"link": {"capabilities": -1}}, "devices.link.capabilities"),
        ({"link": {"capability_text": 0}}, "devices.link.capability_text"),
    ],
)
def test_the_devices_settings_are_checked(
    make_settings: Any, changes: dict[str, Any], problem: str
) -> None:
    with pytest.raises(ConfigError, match=problem):
        make_settings(devices=changes)


def test_the_longest_address_will_do(make_settings: Any) -> None:
    server = "https://" + "a" * 2040
    assert make_settings(devices={"server": server}).devices.server == server


def test_the_cloud_may_wait_for_a_device_as_long_as_the_app_api_allows(make_settings: Any) -> None:
    """The app API's limit on device_answer_timeout, 10 s, which the app follows a request
    for at least (its README, Limits), will do."""
    assert make_settings(devices={"device_answer_timeout": 10}).devices.device_answer_timeout == 10


@pytest.mark.parametrize(("limit", "period"), [(30, 1080), (1, 36), (30, 3600)])
def test_the_cloud_may_relay_to_a_device_as_much_as_the_app_api_allows(
    make_settings: Any, limit: int, period: float
) -> None:
    """The app API's most for device_relay_rate, 30 at once, then 100 an hour (its README,
    Limits), will do, and so will fewer."""
    changes = {"device_relay_rate": {"limit": limit, "period": period}}
    rate = make_settings(devices=changes).devices.device_relay_rate
    assert (rate.limit, rate.period) == (limit, period)


def test_the_rates_of_the_requests_relayed_are_set_for_each_deployment() -> None:
    required = {name for name, f in DevicesSettings.model_fields.items() if f.is_required()}
    assert {"relay_rate", "device_relay_rate"} <= required


def test_how_long_a_session_is_kept_is_set_for_each_deployment() -> None:
    """No default: each deployment's configuration says how long, and how much, a session
    keeps while its device is away, and how long a takeover may take."""
    required = {name for name, field in LinkSettings.model_fields.items() if field.is_required()}
    assert {"resume_window", "replay", "takeover_timeout"} <= required

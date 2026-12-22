# SPDX-License-Identifier: MIT
"""The worker's sweeps of the devices' data (docs/decisions/0016-sweeps.md): the challenges past
their time and the first answers past their retention go, whatever home they are of, and nothing
else does; a sweep skips what a registration holds, without waiting for it."""

import asyncio

import pytest
from app_api import Cloud
from device import Device

from ai_cloud.devices.api import sweeps
from ai_cloud.shared.database import create_engine

pytestmark = pytest.mark.anyio


async def swept(cloud: Cloud, name: str, limit: int = 1000) -> int:
    """What the devices' sweep ``name`` removes in one batch of ``limit``."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        everything = sweeps(cloud.settings.devices, cloud.settings.app_api, engine)
        [sweep] = [each for each in everything if each.name == name]
        return await sweep.remove(limit)
    finally:
        await engine.dispose()


async def test_the_challenges_past_their_time_go_whatever_their_home(cloud) -> None:
    family = await cloud.family()
    elsewhere = await cloud.create_home(family.outsider, name="Nhà Bảo")
    await cloud.challenge(family.owner, family.home)
    await cloud.challenge(family.outsider, elsewhere)
    await cloud.sql("UPDATE devices.challenges SET expire_time = now() - interval '1 second'")
    kept = await cloud.challenge(family.owner, family.home)
    assert await swept(cloud, "devices.expired_challenges") == 2
    assert await swept(cloud, "devices.expired_challenges") == 0
    [[left]] = await cloud.sql("SELECT count(*) FROM devices.challenges")
    assert left == 1
    # The one within its time still registers a device.
    registration = Device().registration(kept["challenge"], kept["server"])
    assert (await cloud.register(family.owner, family.home, registration)).status_code == 201


async def test_a_sweep_skips_a_challenge_that_a_registration_holds(cloud) -> None:
    family = await cloud.family()
    await cloud.challenge(family.owner, family.home)
    await cloud.challenge(family.owner, family.home)
    await cloud.sql("UPDATE devices.challenges SET expire_time = now() - interval '1 second'")
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holding:
            # As a registration that uses its challenge holds it until it ends.
            await holding.exec_driver_sql(
                "SELECT hash FROM devices.challenges ORDER BY hash LIMIT 1 FOR UPDATE"
            )
            assert await asyncio.wait_for(swept(cloud, "devices.expired_challenges"), 5) == 1
            await holding.rollback()
    finally:
        await engine.dispose()
    assert await swept(cloud, "devices.expired_challenges") == 1


async def test_the_first_answers_past_their_retention_go(cloud) -> None:
    family = await cloud.family()
    elsewhere = await cloud.create_home(family.outsider, name="Nhà Bảo")
    old, other, kept = Device(), Device(), Device()
    await cloud.add_device(family.owner, family.home, old)
    await cloud.add_device(family.outsider, elsewhere, other)
    await cloud.add_device(family.owner, family.home, kept)
    retention = cloud.settings.app_api.idempotency_retention
    for which, seconds in (("<>", retention + 1), ("=", retention - 60)):
        await cloud.sql(
            "UPDATE devices.idempotency_keys SET create_time = create_time"
            f" - make_interval(secs => :seconds) WHERE device_id {which} :kept",
            seconds=seconds,
            kept=kept.id,
        )
    # The one kept a minute short of its retention stays.
    assert await swept(cloud, "devices.first_answers") == 2
    assert await swept(cloud, "devices.first_answers") == 0
    [[left]] = await cloud.sql("SELECT device_id FROM devices.idempotency_keys")
    assert left == kept.id
    # The devices stay: only the answers that no retry gets went.
    assert len(await cloud.devices(family.owner, family.home)) == 2

# SPDX-License-Identifier: MIT
"""The lowests that the updates module keeps in PostgreSQL, as the devices and an operator's
``ai-cloud lowest`` reach them (docs/decisions/0014-updates.md)."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.shared.database import create_engine
from ai_cloud.updates.api import Refused, Updates
from ai_cloud.updates.domain.versions import Version

pytestmark = pytest.mark.anyio

LINK = (3, 8)


@pytest.fixture
async def engine(database: str, make_settings: Any) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database, make_settings().database, "ai-cloud tests")
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def updates(engine: AsyncEngine) -> Updates:
    return Updates(engine, link=LINK)


async def test_there_are_no_lowests_at_first(updates: Updates) -> None:
    lowests = await updates.lowests()
    assert (lowests.link, lowests.software) == ({}, {})
    allowed = await updates.allowed([("robot", "concept-v0")])
    assert (allowed.link, allowed.software) == ({}, {})


async def test_a_lowest_is_set_raised_lowered_and_cleared(
    updates: Updates, engine: AsyncEngine
) -> None:
    await updates.set_link("3.6")
    await updates.set_software("robot", "concept-v0", "0.5.0+build.1")
    await updates.set_software("robot", "concept-v1", "1.0.0-rc.1")
    lowests = await updates.lowests()
    assert lowests.link == {3: 6}
    # Kept as SemVer writes it, without its build metadata.
    assert lowests.software == {
        ("robot", "concept-v0"): Version(0, 5, 0),
        ("robot", "concept-v1"): Version(1, 0, 0, ("rc", 1)),
    }
    async with engine.connect() as db:
        kept = await db.execute(text("SELECT version FROM updates.software_lowests ORDER BY model"))
    assert list(kept) == [("0.5.0",), ("1.0.0-rc.1",)]
    # A later one replaces it, lower or higher.
    await updates.set_link("3.8")
    await updates.set_software("robot", "concept-v0", "0.4.0")
    lowests = await updates.lowests()
    assert lowests.link == {3: 8}
    assert lowests.software[("robot", "concept-v0")] == Version(0, 4, 0)
    assert await updates.clear_link("3") is True
    assert await updates.clear_link("3") is False
    assert await updates.clear_software("robot", "concept-v0") is True
    assert await updates.clear_software("robot", "concept-v0") is False
    lowests = await updates.lowests()
    assert lowests.link == {}
    assert lowests.software == {("robot", "concept-v1"): Version(1, 0, 0, ("rc", 1))}


async def test_the_devices_get_the_lowests_of_the_models_they_ask_for(
    updates: Updates,
) -> None:
    await updates.set_link("3.7")
    await updates.set_software("robot", "concept-v0", "0.5.0")
    await updates.set_software("robot", "concept-v1", "0.6.0")
    await updates.set_software("speaker", "concept-v0", "0.7.0")
    allowed = await updates.allowed([("robot", "concept-v0"), ("speaker", "other")])
    assert allowed.link == {3: 7}
    assert allowed.software == {("robot", "concept-v0"): Version(0, 5, 0)}
    # However many models a replica's sessions have.
    many = [("robot", f"model-{each}") for each in range(20_000)]
    await updates.set_software("robot", "model-19999", "1.0.0")
    allowed = await updates.allowed(many)
    assert allowed.software == {("robot", "model-19999"): Version(1, 0, 0)}
    assert (await updates.allowed([])).software == {}


@pytest.mark.parametrize(
    "version",
    [
        "2.0",  # a major that the cloud no longer speaks, at a minor below its newest
        "4.0",  # one that it does not speak yet
        "3.9",  # above the newest minor that it speaks, which would refuse every device
        "3",
    ],
)
async def test_a_lowest_of_the_link_that_would_refuse_every_device_is_refused(
    updates: Updates, version: str
) -> None:
    with pytest.raises(Refused) as refused:
        await updates.set_link(version)
    assert version not in str(refused.value)
    assert (await updates.lowests()).link == {}


@pytest.mark.parametrize(
    ("kind", "model", "version"),
    [
        ("robot", "concept-v0", "v1.0.0"),
        ("robot", "concept-v0", "1.0"),
        ("Robot", "concept-v0", "1.0.0"),  # a kind is a code
        ("robot", "concept v0", "1.0.0"),  # a model is a name
        ("robot", "", "1.0.0"),
    ],
)
async def test_a_lowest_software_that_no_hello_can_meet_is_refused(
    updates: Updates, kind: str, model: str, version: str
) -> None:
    with pytest.raises(Refused):
        await updates.set_software(kind, model, version)
    assert (await updates.lowests()).software == {}


async def test_clearing_names_a_major_that_the_cloud_link_can_name(updates: Updates) -> None:
    await updates.set_link("3.8")
    for major in ("40000", "3.8", "abc"):
        with pytest.raises(Refused):
            await updates.clear_link(major)
    assert (await updates.lowests()).link == {3: 8}


async def test_clearing_names_a_kind_and_model_that_a_hello_can_name(updates: Updates) -> None:
    for kind, model in (("Robot", "concept-v0"), ("robot", "concept v0")):
        with pytest.raises(Refused):
            await updates.clear_software(kind, model)

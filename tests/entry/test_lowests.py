# SPDX-License-Identifier: MIT
"""``ai-cloud lowest``: an operator shows and changes the lowest versions that the cloud
allows, while it runs (docs/decisions/0014-updates.md)."""

import asyncio
import json
from typing import Any

import pytest

from ai_cloud.__main__ import main
from ai_cloud.devices.domain.link import MAJOR, MINOR
from ai_cloud.entry.lowests import shown
from ai_cloud.updates.domain.lowests import Lowests
from ai_cloud.updates.domain.versions import Version

pytestmark = pytest.mark.anyio


@pytest.fixture
def lowest(database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run ``ai-cloud lowest`` with these arguments against the tests' database; its exit
    status, its output read as JSON, and its errors."""
    monkeypatch.setenv("AI_CLOUD_DATABASE_URL", database)

    async def run(*arguments: str) -> tuple[int, Any, str]:
        capsys.readouterr()
        # Its own event loop, as a command has.
        status = await asyncio.to_thread(
            main, ["lowest", "--environment", "development", *arguments]
        )
        out, err = capsys.readouterr()
        return status, json.loads(out) if out else None, err

    return run


async def test_an_operator_shows_sets_and_clears_the_lowests(lowest: Any) -> None:
    assert await lowest("show") == (0, {"link": [], "software": []}, "")
    status, shown, _ = await lowest("set-link", "3.8")
    assert (status, shown) == (0, {"link": ["3.8"], "software": []})
    status, shown, _ = await lowest("set-software", "robot", "concept-v1", "1.0.0+build.1")
    status, shown, _ = await lowest("set-software", "robot", "concept-v0", "0.5.0")
    assert status == 0
    assert shown == {
        "link": ["3.8"],
        "software": [
            {"kind": "robot", "model": "concept-v0", "version": "0.5.0"},
            {"kind": "robot", "model": "concept-v1", "version": "1.0.0"},
        ],
    }
    status, shown, _ = await lowest("clear-link", "3")
    assert (status, shown["link"]) == (0, [])
    status, shown, _ = await lowest("clear-software", "robot", "concept-v1")
    assert (status, len(shown["software"])) == (0, 1)
    assert (await lowest("show"))[1] == shown


@pytest.mark.parametrize(
    "arguments",
    [
        ("set-link", "4.0"),
        # Above the minor that the cloud speaks.
        ("set-link", f"{MAJOR}.{MINOR + 1}"),
        ("set-software", "robot", "concept-v0", "v1.0.0"),
        ("set-software", "Robot", "concept-v0", "1.0.0"),
        ("clear-software", "robot", "concept v0"),
        # Wider than the column it is stored in, which the database would name in its error.
        ("clear-link", "40000"),
        ("clear-link", "abc"),
        ("clear-link", "3 "),
    ],
)
async def test_a_lowest_that_no_device_can_meet_is_refused(
    lowest: Any, arguments: tuple[str, ...]
) -> None:
    status, shown, err = await lowest(*arguments)
    assert (status, shown) == (2, None)
    assert err.startswith("error: ")
    # The error names no value (SEC-5).
    assert all(argument not in err for argument in arguments[1:])
    assert (await lowest("show"))[1] == {"link": [], "software": []}


@pytest.mark.parametrize(
    "arguments", [("clear-link", "3"), ("clear-software", "robot", "concept-v0")]
)
async def test_clearing_a_lowest_that_there_is_not_fails(
    lowest: Any, arguments: tuple[str, ...]
) -> None:
    status, shown, err = await lowest(*arguments)
    assert (status, shown) == (1, None)
    assert err.startswith("error: ")


async def test_the_command_needs_the_database(lowest: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_CLOUD_DATABASE_URL")
    status, shown, err = await lowest("show")
    assert (status, shown) == (2, None)
    assert "AI_CLOUD_DATABASE_URL" in err


def test_the_lowests_are_shown_in_order() -> None:
    # A major that the cloud spoke before keeps its lowest until an operator clears it.
    lowests = Lowests(
        {3: 8, 2: 4},
        {("speaker", "a"): Version(1, 0, 0), ("robot", "b"): Version(0, 5, 0, ("rc", 1))},
    )
    assert shown(lowests) == {
        "link": ["2.4", "3.8"],
        "software": [
            {"kind": "robot", "model": "b", "version": "0.5.0-rc.1"},
            {"kind": "speaker", "model": "a", "version": "1.0.0"},
        ],
    }

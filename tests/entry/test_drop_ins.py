# SPDX-License-Identifier: MIT
"""``ai-cloud drop-in``: an operator shows the service's switch of Drop In, and turns it on or
off, while the cloud runs (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md)."""

import asyncio
import json
from typing import Any

import pytest

from ai_cloud.__main__ import main

pytestmark = pytest.mark.anyio


@pytest.fixture
def drop_in(database: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run ``ai-cloud drop-in`` with these arguments against the tests' database; its exit
    status, its output read as JSON, and its errors."""
    monkeypatch.setenv("AI_CLOUD_DATABASE_URL", database)

    async def run(*arguments: str) -> tuple[int, Any, str]:
        capsys.readouterr()
        # Its own event loop, as a command has.
        status = await asyncio.to_thread(
            main, ["drop-in", "--environment", "development", *arguments]
        )
        out, err = capsys.readouterr()
        return status, json.loads(out) if out else None, err

    return run


# The line that the service logs as the switch is turned.
TURNED = "the service's switch of Drop In was turned"


async def test_an_operator_shows_and_turns_the_switch(drop_in: Any) -> None:
    # Off, as it starts; showing it logs nothing.
    assert await drop_in("show") == (0, {"on": False}, "")
    # Turning it as it is changes nothing, and is logged as each turn is.
    for action, on in [("on", True), ("on", True), ("off", False)]:
        status, shown, err = await drop_in(action)
        assert (status, shown) == (0, {"on": on})
        assert err.count(TURNED) == 1
        assert await drop_in("show") == (0, {"on": on}, "")


async def test_the_command_needs_the_database(
    drop_in: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AI_CLOUD_DATABASE_URL")
    status, shown, err = await drop_in("show")
    assert (status, shown) == (2, None)
    assert "AI_CLOUD_DATABASE_URL" in err

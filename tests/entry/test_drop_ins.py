# SPDX-License-Identifier: MIT
"""``ai-cloud drop-in``: an operator shows the service's switch of Drop In, and turns it on or
off, while the cloud runs (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md)."""

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from ai_cloud.__main__ import main
from ai_cloud.shared.config import CONFIG_DIR_ENV, default_config_dir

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


async def test_the_command_warns_of_a_switch_on_that_no_server_serves(
    drop_in: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A deployment that names no LiveKit server offers no Drop In, whatever the switch."""
    config = Path(shutil.copytree(default_config_dir(), tmp_path / "config"))
    (config / "local.toml").write_bytes(b'[livekit]\nurl = ""\napi_url = ""\n')
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config))
    unserved = "no LiveKit server is named"
    status, shown, err = await drop_in("show")
    assert (status, shown) == (0, {"on": False})
    assert unserved not in err
    status, shown, err = await drop_in("on")
    assert (status, shown) == (0, {"on": True})
    assert unserved in err

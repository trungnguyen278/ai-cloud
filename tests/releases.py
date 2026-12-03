# SPDX-License-Identifier: MIT
"""The releases that the update channels offer, as the devices' ``Releases`` port gives them,
for tests that reach no publisher: those of the update channels' example files, or none; and
a cloud that reads those files as if their publisher served them."""

import json
from typing import Any

import pytest
from app_api import Cloud

from ai_cloud.shared.protocols import platform_dir
from ai_cloud.updates import api as updates_api
from ai_cloud.updates.domain.channels import ChannelFile, announced
from ai_cloud.updates.ports import Fetched


def example(name: str) -> dict[str, Any]:
    """The channel file of the update channels' example ``name``, such as ``stable``."""
    path = platform_dir() / "updates" / "examples" / f"{name}.json"
    loaded = json.loads(path.read_text(encoding="utf-8"))
    [file] = [step["message"] for step in loaded["messages"] if "message" in step]
    return file


class Releases:
    """The releases that ``files`` offer, each the file of its channel: none without one."""

    def __init__(self, *files: dict[str, Any]) -> None:
        self.files = {file.channel: file for file in map(ChannelFile.read, files)}

    def announced(
        self, channel: str, kind: str, model: str, software: str, available: str | None
    ) -> str | None:
        file = self.files.get(channel)
        if file is None:
            return None
        return announced(file, channel, kind, model, software, available)

    def notes(self, channel: str, kind: str, model: str, version: str) -> str | None:
        file = self.files.get(channel)
        release = None if file is None else file.release(kind, model, version)
        return None if release is None else release.notes


class Published:
    """The update channels' example files, at any address that ends in their name, as their
    publisher would serve them."""

    def __init__(self, *_: Any) -> None:
        pass

    async def read(self, address: str, etag: str | None) -> Fetched | None:
        name = address.rsplit("/", 1)[-1].removesuffix(".json")
        return Fetched(json.dumps(example(name)).encode(), None)


async def publishing(make_cloud: Any, monkeypatch: pytest.MonkeyPatch, **changes: Any) -> Cloud:
    """A cloud that reads the example files of stable and beta."""
    monkeypatch.setattr(updates_api, "HttpPublisher", Published)
    channels = {name: f"https://updates.example/v1/{name}.json" for name in ("stable", "beta")}
    return await make_cloud(updates={"channels": channels}, **changes)

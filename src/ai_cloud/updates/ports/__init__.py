# SPDX-License-Identifier: MIT
"""What the updates need from outside: their store, and the channels' publisher."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from ai_cloud.updates.domain.lowests import Lowests


class Store(Protocol):
    """The lowests, which an operator changes while the cloud runs. Each call stands alone."""

    async def lowests(self, models: Collection[tuple[str, str]] | None) -> Lowests:
        """The lowest of each major of the cloud link, and the lowest software of each of
        ``models``, a kind and a model each, that has one; of every kind and model, if
        ``models`` is None."""
        ...

    async def set_link(self, major: int, minor: int, now: datetime) -> None:
        """Make ``minor`` the lowest of ``major``."""
        ...

    async def clear_link(self, major: int) -> bool:
        """Allow every minor of ``major``; whether it had a lowest."""
        ...

    async def set_software(self, kind: str, model: str, version: str, now: datetime) -> None:
        """Make ``version``, which SemVer reads, the lowest software of ``kind`` and
        ``model``."""
        ...

    async def clear_software(self, kind: str, model: str) -> bool:
        """Hold ``kind`` and ``model`` to no lowest; whether they had one."""
        ...


@dataclass(frozen=True)
class Fetched:
    """A channel's file, as its publisher served it: its bytes, and its ETag, if it has one."""

    body: bytes
    etag: str | None


class Publisher(Protocol):
    """Where the channels' files are published (platform/protocols/updates/README.md, Reading
    the file)."""

    async def read(self, address: str, etag: str | None) -> Fetched | None:
        """The file at ``address``; None if it has not changed since the copy whose ETag is
        ``etag``. ``FileUnreadable`` if it cannot be read, or is larger than the protocol
        allows."""
        ...

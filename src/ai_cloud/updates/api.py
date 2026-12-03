# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of the updates.

The api process gives ``Updates`` to the devices, which read the lowests that it keeps at each
hello, at each check of their sessions and for the app; ``ai-cloud lowest`` changes them;
``ai-cloud migrate`` runs ``MIGRATIONS``. It gives them ``Channels`` too, which reads the
channels' files while it runs ``Channels.run``: the devices announce what they offer, and
give the app the address of its notes.
"""

import asyncio
from collections.abc import Collection

from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.updates.adapters.http import HttpPublisher, client
from ai_cloud.updates.adapters.postgres import PostgresStore
from ai_cloud.updates.db.tables import MIGRATIONS
from ai_cloud.updates.domain.errors import Refused, UpdatesError
from ai_cloud.updates.domain.lowests import Lowests
from ai_cloud.updates.service import ChannelsService, LowestsService
from ai_cloud.updates.settings import UpdatesSettings

__all__ = [
    "MIGRATIONS",
    "Channels",
    "Lowests",
    "Refused",
    "Updates",
    "UpdatesError",
    "UpdatesSettings",
]


class Updates:
    """The updates module, put together for a process."""

    def __init__(self, engine: AsyncEngine, *, link: tuple[int, int]) -> None:
        """``link`` is the version of the cloud link that the cloud speaks: its major, and its
        newest minor."""
        self._lowests = LowestsService(PostgresStore(engine), link=link)

    async def allowed(self, models: Collection[tuple[str, str]]) -> Lowests:
        """The lowests that apply to devices of ``models``, a kind and a model each: what
        the devices' ``Lowests`` port asks."""
        return await self._lowests.allowed(models)

    async def lowests(self) -> Lowests:
        """Every lowest."""
        return await self._lowests.lowests()

    async def set_link(self, version: str) -> None:
        """Make ``version``, ``major.minor``, the lowest of its major of the cloud link;
        ``Refused`` if the cloud does not speak it."""
        await self._lowests.set_link(version)

    async def clear_link(self, major: str) -> bool:
        """Allow every minor of ``major``, such as 3; whether it had a lowest. ``Refused`` if
        it is no major of the cloud link."""
        return await self._lowests.clear_link(major)

    async def set_software(self, kind: str, model: str, version: str) -> None:
        """Make ``version`` the lowest software of ``kind`` and ``model``; ``Refused`` if
        SemVer cannot read it, or no hello can name them."""
        await self._lowests.set_software(kind, model, version)

    async def clear_software(self, kind: str, model: str) -> bool:
        """Hold ``kind`` and ``model`` to no lowest; whether they had one."""
        return await self._lowests.clear_software(kind, model)


class Channels:
    """The channels' files, put together for the api process: what the devices' ``Releases``
    port asks."""

    def __init__(self, settings: UpdatesSettings) -> None:
        """The reads have a client of their own, which ``aclose`` closes."""
        self._http = client()
        self._channels = ChannelsService(
            HttpPublisher(self._http, settings.channel_timeout),
            addresses=settings.channels,
            check=settings.channel_check,
        )

    async def run(self, stop: asyncio.Event) -> None:
        """Read every channel's file at once, then every ``channel_check``, until ``stop`` is
        set."""
        await self._channels.run(stop)

    async def aclose(self) -> None:
        """Close the reads' connections, once ``run`` has returned."""
        await self._http.aclose()

    def announced(
        self, channel: str, kind: str, model: str, software: str, available: str | None
    ) -> str | None:
        """The version to announce to a device: the one that its channel offers it, if above
        what it reports as ``available``, or it reports none."""
        return self._channels.announced(channel, kind, model, software, available)

    def notes(self, channel: str, kind: str, model: str, version: str) -> str | None:
        """The address of the notes of ``version``, for ``kind`` and ``model``, from the file
        of ``channel``."""
        return self._channels.notes(channel, kind, model, version)

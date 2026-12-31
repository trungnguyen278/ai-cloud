# SPDX-License-Identifier: MIT
"""The channels' files, which each replica of the api reads every ``channel_check`` from the
addresses in its configuration, to announce to each device the release that its channel
offers it, and to give the app the address of its notes (the cloud link 3.9, Update notices;
the app API 1.11; docs/decisions/0015-update-notices-and-requests.md).

A replica keeps the last file of each channel that it could read and took, in memory: a
file that it cannot read, or does not take, changes nothing, and it reads again at the next
check, as a device does (platform/protocols/updates/README.md, Reading the file). It takes a
file that is JSON that every side can hold, that the protocol's schema passes, and whose
``channel`` is the one whose address it read: a file of another channel offers nothing. It
warns of each reason why a channel's reading fails once, however they take turns, until the
channel's file can be read again, which it says once too, as the pool and the rates do of
their stores (docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md, decision 4).
"""

import asyncio
import contextlib
import logging
from collections.abc import Mapping

from ai_cloud.shared.protocols import Unreadable, protocol_schema, read_json
from ai_cloud.updates.domain.channels import PROTOCOL, ChannelFile, announced
from ai_cloud.updates.domain.errors import FileUnreadable
from ai_cloud.updates.ports import Publisher

log = logging.getLogger(__name__)


class ChannelsService:
    def __init__(self, publisher: Publisher, *, addresses: Mapping[str, str], check: float) -> None:
        """``addresses`` names the file of each channel that the cloud reads, every ``check``
        seconds."""
        self._publisher = publisher
        self._addresses = dict(addresses)
        self._check = check
        self._schema = protocol_schema(PROTOCOL, "from_publisher")
        self._files: dict[str, ChannelFile] = {}
        self._etags: dict[str, str] = {}
        # The reasons warned of since each channel whose reading fails could last be read.
        self._failing: dict[str, set[str]] = {}

    async def run(self, stop: asyncio.Event) -> None:
        """Read every channel's file at once, then every ``check``, until ``stop`` is set."""
        while not stop.is_set():
            await self.refresh()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._check):
                    await stop.wait()

    async def refresh(self) -> None:
        """Read every channel's file once. A channel that fails, however it fails, stops
        none of the others."""
        for channel, address in self._addresses.items():
            try:
                await self._refresh(channel, address)
            except FileUnreadable as error:
                self._failed(channel, str(error))
                continue
            except Exception as error:
                # A failure that no check foresaw, named by its type, as the reads name a
                # failure to connect. The channel's tag, the one thing of the cloud's own
                # that a read sends, goes too, in case it is the cause: the next read asks
                # without it.
                self._etags.pop(channel, None)
                reason = f"an unexpected failure: {type(error).__name__}"
                self._failed(channel, reason, unexpected=True)
                continue
            if self._failing.pop(channel, None) is not None:
                log.info("a channel's file can be read again", extra={"channel": channel})

    def _failed(self, channel: str, reason: str, *, unexpected: bool = False) -> None:
        """Warn that ``channel``'s reading fails for ``reason``, unless it was said already
        since the channel's file could last be read: with the exception being handled if
        ``unexpected``."""
        warned = self._failing.setdefault(channel, set())
        if reason in warned:
            return
        warned.add(reason)
        log.warning(
            "a channel's file cannot be read: the cloud keeps what it knew",
            exc_info=unexpected,
            extra={"channel": channel, "reason": reason},
        )

    def announced(
        self, channel: str, kind: str, model: str, software: str, available: str | None
    ) -> str | None:
        """The version to announce to a device of ``kind`` and ``model`` that runs
        ``software``, follows ``channel`` and reports ``available``: the one that the
        channel's file offers it, if above ``available``, or if it reports none; None
        otherwise, and while the cloud knows no file of the channel (Update notices)."""
        file = self._files.get(channel)
        if file is None:
            return None
        return announced(file, channel, kind, model, software, available)

    def notes(self, channel: str, kind: str, model: str, version: str) -> str | None:
        """The address of the notes of the release of ``version`` for ``kind`` and ``model``,
        as the file of ``channel`` gives it; None if it gives none, or lists no such release
        (the app API 1.11, Reading a home's devices: notes)."""
        file = self._files.get(channel)
        release = None if file is None else file.release(kind, model, version)
        return None if release is None else release.notes

    async def _refresh(self, channel: str, address: str) -> None:
        fetched = await self._publisher.read(address, self._etags.get(channel))
        if fetched is None:
            return  # unchanged since the copy held
        try:
            data = read_json(fetched.body)
        except Unreadable as why:
            raise FileUnreadable(f"the file is not JSON that the cloud reads: {why}") from None
        problem = self._schema.problem(data)
        if problem is not None:
            raise FileUnreadable(f"the file fails its schema: {problem}")
        if data["channel"] != channel:
            raise FileUnreadable("the file is of another channel")
        file = ChannelFile.read(data)
        first = channel not in self._files
        self._files[channel] = file
        if fetched.etag is None:
            self._etags.pop(channel, None)
        else:
            self._etags[channel] = fetched.etag
        if first:
            log.info("a channel's file was read", extra={"channel": channel})

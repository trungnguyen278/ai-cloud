# SPDX-License-Identifier: MIT
"""The Drop Ins, as the devices' sessions see them: the conversations of the cloud link that
the cloud holds with the devices (the cloud link 3.15, Conversations, Drop In). A session asks
what its device holds, and why one ended, and tells how the device ended one, or that it ends
one itself; the devices' ``Conversations`` port."""

import logging
from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID

from ai_cloud.devices.api import Held
from ai_cloud.drop_ins.ports import Store

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class HeldDropIns:
    def __init__(self, store: Store) -> None:
        self._store = store

    async def current(self, device_id: UUID) -> Held | None:
        """The Drop In that the cloud holds with the device, if any: pending, or under way."""
        async with self._store.transaction() as store:
            drop_in = await store.current(device_id)
        if drop_in is None:
            return None
        return Held(drop_in.id, drop_in.start_time is not None, drop_in=True)

    async def held(self, drop_in_ids: Collection[UUID]) -> dict[UUID, str | None]:
        """Those of ``drop_in_ids`` that the cloud knows, and why each ended, if it did."""
        async with self._store.transaction() as store:
            return await store.ends(drop_in_ids)

    async def ended(self, device_id: UUID, drop_in_id: UUID, reason: str) -> None:
        """The device ended ``drop_in_id``, for ``reason``: one that it ended before the cloud
        saw it join, it took, and it becomes a record."""
        async with self._store.transaction() as store:
            ended = await store.end(drop_in_id, reason, now(), device_id=device_id, by_device=True)
        if ended:
            log.info("a device ended a Drop In", extra={"drop_in": str(drop_in_id)})

    async def end(self, device_id: UUID, drop_in_id: UUID, reason: str) -> None:
        """The cloud ends ``drop_in_id`` of ``device_id``, for ``reason``, and the session sends
        its end itself."""
        async with self._store.transaction() as store:
            ended = await store.end(drop_in_id, reason, now(), device_id=device_id)
        if ended:
            log.info(
                "a device's session ended its Drop In",
                extra={"drop_in": str(drop_in_id), "reason": reason},
            )

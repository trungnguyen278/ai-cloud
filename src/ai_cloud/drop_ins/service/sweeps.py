# SPDX-License-Identifier: MIT
"""What the worker does for Drop In: it closes the room of each that ends, and has its device's
session send the cloud's end; it sweeps those that nothing holds any more, and the records past
drop_in_retention (docs/decisions/0016-sweeps.md, docs/decisions/0021-livekit-rooms.md,
docs/decisions/0022-drop-in-records.md)."""

import logging
from datetime import UTC, datetime, timedelta

from ai_cloud.devices.api import EndReason
from ai_cloud.drop_ins.domain.events import DropInEnded
from ai_cloud.drop_ins.domain.model import State
from ai_cloud.drop_ins.ports import Registry, Rooms, Store
from ai_cloud.drop_ins.settings import DropInsSettings
from ai_cloud.shared.events import Event

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Closings:
    """The consumer of each Drop In's end. ``rooms`` is None when the deployment names no
    LiveKit server: no room is open there to close."""

    def __init__(self, rooms: Rooms | None, registry: Registry) -> None:
        self._rooms = rooms
        self._registry = registry

    async def drop_in_ended(self, event: Event) -> None:
        """Have the device's session checked, which sends the cloud's end of a Drop In that the
        cloud ended, then close its room: both sides leave it (the cloud link, Ending). A
        device that sees the room close first learns it from LiveKit as the room deleted, not
        as a loss. Each step may run twice, to the same end."""
        ended = DropInEnded.from_data(event.data)
        await self._registry.check([ended.device_id])
        if self._rooms is not None:
            await self._rooms.close_room(str(ended.drop_in_id))


class Sweeps:
    def __init__(
        self, settings: DropInsSettings, store: Store, registry: Registry, rooms: Rooms | None
    ) -> None:
        self._abandoned_after = timedelta(seconds=settings.abandoned_after)
        self._unstarted_retention = timedelta(seconds=settings.unstarted_retention)
        self._retention = timedelta(seconds=settings.drop_in_retention)
        self._store = store
        self._registry = registry
        self._rooms = rooms

    async def abandoned(self, limit: int) -> int:
        """End, error, the Drop Ins that no request waits for any more, and that their device
        neither joined nor refused: the request's replica stopped."""
        moment = now()
        async with self._store.transaction() as store:
            return await store.end_abandoned(
                EndReason.ERROR, moment, before=moment - self._abandoned_after, limit=limit
            )

    async def unstarted(self, limit: int) -> int:
        """Forget the Drop Ins that ended before their device joined, once their sessions no
        longer read why."""
        async with self._store.transaction() as store:
            return await store.sweep_unstarted(
                before=now() - self._unstarted_retention, limit=limit
            )

    async def records(self, limit: int) -> int:
        """Forget the records that ended more than drop_in_retention ago (the app API 1.17,
        Dropping in: "Each goes after drop_in_retention"; PRIV-4)."""
        async with self._store.transaction() as store:
            return await store.sweep_records(before=now() - self._retention, limit=limit)

    async def orphans(self, limit: int) -> int:
        """End the Drop Ins that nothing holds any more: on a device that its home no longer
        holds, which ends not_allowed, as its removal does (the app API 1.17, Removing a
        device), when no session of the device was there to end it; under way in a room that
        LiveKit closed once everyone left it, which ends error, the cloud link's "anything
        else"; and, once the deployment names no LiveKit server, every one, not_allowed, as
        the switch's turn off ends them, since the service then allows none. All of them,
        ``limit`` at a time, but those that another transaction holds, which a later pass
        sees again (docs/decisions/0016-sweeps.md); how many ended."""
        ended = 0
        after = None
        while True:
            async with self._store.transaction() as store:
                unended = await store.unended(after=after, limit=limit)
            if not unended:
                return ended
            after = unended[-1].id
            registered = await self._registry.registered({d.device_id for d in unended})
            live = [d for d in unended if d.state is State.LIVE and d.device_id in registered]
            open_rooms = (
                set()
                if self._rooms is None
                else await self._rooms.open_rooms([str(d.id) for d in live])
            )
            ending = []
            for drop_in in unended:
                if self._rooms is None or drop_in.device_id not in registered:
                    ending.append((drop_in, EndReason.NOT_ALLOWED))
                elif drop_in in live and str(drop_in.id) not in open_rooms:
                    ending.append((drop_in, EndReason.ERROR))
            if not ending:
                continue
            moment = now()
            async with self._store.transaction() as store:
                held = await store.hold_unended([drop_in.id for drop_in, _ in ending])
                for drop_in, reason in ending:
                    if drop_in.id in held and await store.end(
                        drop_in.id, reason, moment, device_id=drop_in.device_id
                    ):
                        ended += 1

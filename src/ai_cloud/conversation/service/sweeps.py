# SPDX-License-Identifier: MIT
"""What the worker does for the conversations: it closes the room of each that ends, and has
its device's session send the cloud's end; it ends those that nothing holds any more, and
forgets those past ended_retention (docs/decisions/0016-sweeps.md,
docs/decisions/0031-conversations.md)."""

import logging
from datetime import UTC, datetime, timedelta

from ai_cloud.conversation.domain.events import ConversationEnded
from ai_cloud.conversation.ports import Registry, Rooms, Store
from ai_cloud.conversation.settings import ConversationSettings
from ai_cloud.devices.api import EndReason
from ai_cloud.shared.events import Event

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Closings:
    """The consumer of each conversation's end. ``rooms`` is None when the deployment names
    no LiveKit server: no room is open there to close."""

    def __init__(self, rooms: Rooms | None, registry: Registry) -> None:
        self._rooms = rooms
        self._registry = registry

    async def conversation_ended(self, event: Event) -> None:
        """Have the device's session checked, which sends the cloud's end of a conversation
        that the cloud ended, then close its room, which the agent leaves: both sides leave it
        (the cloud link, Ending). Each step may run twice, to the same end."""
        ended = ConversationEnded.from_data(event.data)
        await self._registry.check([ended.device_id])
        if self._rooms is not None:
            await self._rooms.close_room(str(ended.conversation_id))


class Sweeps:
    def __init__(
        self,
        settings: ConversationSettings,
        store: Store,
        registry: Registry,
        rooms: Rooms | None,
    ) -> None:
        self._opening_time = timedelta(seconds=settings.opening_time)
        self._retention = timedelta(seconds=settings.ended_retention)
        self._store = store
        self._registry = registry
        self._rooms = rooms

    async def ended(self, limit: int) -> int:
        """Forget the conversations that ended more than ended_retention ago, once their
        sessions no longer read why."""
        async with self._store.transaction() as store:
            return await store.sweep_ended(before=now() - self._retention, limit=limit)

    async def orphans(self, limit: int) -> int:
        """End ``error`` the conversations that nothing holds any more: on a device that its
        home no longer holds, when no session of the device was there to end it; in a room
        that LiveKit closed once everyone left it, or that never opened, once past
        opening_time; and, once the deployment names no LiveKit server, every one. All of
        them, ``limit`` at a time, but those that another transaction holds, which a later
        pass sees again (docs/decisions/0016-sweeps.md); how many ended."""
        ended = 0
        after = None
        while True:
            async with self._store.transaction() as store:
                unended = await store.unended(after=after, limit=limit)
            if not unended:
                return ended
            after = unended[-1].id
            moment = now()
            registered = await self._registry.registered({c.device_id for c in unended})
            # Those whose rooms should be open: younger ones may be opening still.
            opened = {
                str(c.id)
                for c in unended
                if c.device_id in registered and c.create_time < moment - self._opening_time
            }
            open_rooms = set() if self._rooms is None else await self._rooms.open_rooms(opened)
            ending = [
                c
                for c in unended
                if self._rooms is None
                or c.device_id not in registered
                or (str(c.id) in opened and str(c.id) not in open_rooms)
            ]
            if not ending:
                continue
            async with self._store.transaction() as store:
                held = await store.hold_unended([c.id for c in ending])
                for conversation in ending:
                    if conversation.id in held and await store.end(
                        conversation.id,
                        EndReason.ERROR,
                        moment,
                        device_id=conversation.device_id,
                    ):
                        ended += 1

# SPDX-License-Identifier: MIT
"""The conversations that the devices ask for, as their sessions see them: the cloud opens
each in a room that the agent joins (the cloud link, Conversations, Opening one;
docs/decisions/0031-conversations.md). A session asks what its device holds, and why one ended,
and tells how the device ended one, or that it ends one itself; the devices'
``Conversations`` port, with Drop In's beside it."""

import asyncio
import logging
from collections.abc import Collection
from datetime import UTC, datetime
from uuid import UUID

from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.ports import Registrations, Rooms, Store
from ai_cloud.devices.api import Code, EndReason, Held, Opened, Refused, Requested, device_identity

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Conversations:
    """``rooms`` is None when the deployment names no LiveKit server: the cloud then opens no
    conversation, and answers each request ``unavailable``. ``room_timeout``, the seconds an
    opening waits for its room."""

    def __init__(
        self,
        store: Store,
        registrations: Registrations,
        rooms: Rooms | None,
        *,
        agent: str,
        room_timeout: float,
    ) -> None:
        self._store = store
        self._registrations = registrations
        self._rooms = rooms
        self._agent = agent
        self._room_timeout = room_timeout

    async def open(self, requested: Requested) -> Opened | Refused:
        """Open the conversation that ``requested`` asks for: kept first, in place of the one
        that its device was in, which ends ``error``, since the device asks for one outside
        any; then its room, which LiveKit dispatches the agent to as it makes it, so that the
        agent finds the conversation kept as it joins (docs/decisions/0031-conversations.md,
        decisions 2 and 6). Once it is kept, the device's registration is checked again: a
        removal of the device since its session read it either finds the conversation, or
        came before the check, which forgets it (decision 12). A room that does not open
        within ``room_timeout`` ends it ``error``, and its event closes the room should it
        open later; so does an opening that fails or is cancelled, as when its session ends.
        Refused ``unavailable`` without a server, when the identifier is taken, when the
        device left its home, or when the room does not open; the store's failure, the
        caller's."""
        if self._rooms is None:
            return Refused(Code.UNAVAILABLE)
        conversation = Conversation(
            id=requested.conversation,
            home_id=requested.home_id,
            device_id=requested.device_id,
            registered=requested.registered,
            trigger=requested.trigger,
            battery=requested.battery,
            charging=requested.charging,
            time_zone=requested.time_zone,
            languages=requested.languages,
            create_time=now(),
        )
        async with self._store.transaction() as store:
            await store.end_current(
                conversation.device_id, EndReason.ERROR, conversation.create_time
            )
            added = await store.add(conversation)
        if not added:
            log.warning(
                "a conversation was not kept: its identifier is taken, or its device is in"
                " another that a transaction kept meanwhile",
                extra=_about(conversation),
            )
            return Refused(Code.UNAVAILABLE)
        try:
            return await self._open(conversation, self._rooms)
        except BaseException:
            # An opening that fails, or is cancelled, leaves no conversation waiting for it.
            await asyncio.shield(self._forsake(conversation))
            raise

    async def _open(self, conversation: Conversation, rooms: Rooms) -> Opened | Refused:
        """Open the room of ``conversation``, which is kept, while its device is in its
        home."""
        if not await self._registered(conversation):
            return Refused(Code.UNAVAILABLE)
        about = _about(conversation)
        room = str(conversation.id)
        opened = False
        try:
            async with asyncio.timeout(self._room_timeout):
                await rooms.open_room(room, agent=self._agent)
            opened = True
        except TimeoutError:
            log.warning("LiveKit did not open a conversation's room in time", extra=about)
        except Exception:
            log.exception("a conversation's room did not open", extra=about)
        if not opened:
            async with self._store.transaction() as store:
                await store.end(conversation.id, EndReason.ERROR, now())
            return Refused(Code.UNAVAILABLE)
        log.info("a conversation opened", extra=about)
        token = rooms.token(room, device_identity(conversation.device_id), data=True)
        return Opened(rooms.url, token)

    async def _forsake(self, conversation: Conversation) -> None:
        """End ``conversation``, whose opening failed or was cancelled, ``error``, while its
        device is in its home."""
        if await self._registered(conversation):
            async with self._store.transaction() as store:
                await store.end(conversation.id, EndReason.ERROR, now())

    async def _registered(self, conversation: Conversation) -> bool:
        """Whether the home of the device of ``conversation`` still holds it under the
        registration that it asked under; what the cloud keeps of that registration goes
        otherwise, ``conversation`` with it (the cloud link, leave: "deletes what it keeps of
        the device")."""
        device_id, registered = conversation.device_id, conversation.registered
        if await self._registrations.holds(device_id, registered):
            return True
        async with self._store.transaction() as store:
            await store.forget_registration(device_id, registered)
        log.info(
            "an opening's device left its home: its conversations are forgotten",
            extra=_about(conversation),
        )
        return False

    async def current(self, device_id: UUID) -> Held | None:
        """The conversation that the cloud holds with the device, if any: one that it opened,
        which the device holds from its start, which it cannot refuse."""
        async with self._store.transaction() as store:
            conversation = await store.current(device_id)
        return None if conversation is None else Held(conversation.id, True, drop_in=False)

    async def held(self, conversation_ids: Collection[UUID]) -> dict[UUID, str | None]:
        """Those of ``conversation_ids`` that the cloud knows, and why each ended, if it did."""
        async with self._store.transaction() as store:
            return await store.ends(conversation_ids)

    async def ended(self, device_id: UUID, conversation_id: UUID, reason: str) -> None:
        """The device ended ``conversation_id``, for ``reason``."""
        async with self._store.transaction() as store:
            ended = await store.end(conversation_id, reason, now(), device_id=device_id)
        if ended:
            log.info(
                "a device ended its conversation",
                extra={"conversation": str(conversation_id), "reason": reason},
            )

    async def end(self, device_id: UUID, conversation_id: UUID, reason: str) -> None:
        """The cloud ends ``conversation_id`` of ``device_id``, for ``reason``, and the session
        sends its end itself."""
        async with self._store.transaction() as store:
            ended = await store.end(conversation_id, reason, now(), device_id=device_id)
        if ended:
            log.info(
                "a device's session ended its conversation",
                extra={"conversation": str(conversation_id), "reason": reason},
            )


def _about(conversation: Conversation) -> dict[str, str]:
    """What a log says of ``conversation``."""
    return {"conversation": str(conversation.id), "device": str(conversation.device_id)}

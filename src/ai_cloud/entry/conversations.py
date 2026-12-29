# SPDX-License-Identifier: MIT
"""The devices' one ``Conversations`` port, over the modules that keep the conversations that
the cloud holds with devices: the conversation module's, which the devices ask for, and Drop
In's (the cloud link, Conversations; docs/decisions/0031-conversations.md). A device holds one
at a time, of either."""

import logging
from collections.abc import Collection
from uuid import UUID

from ai_cloud.conversation.api import ConversationModule
from ai_cloud.devices.api import Code, Held, Opened, Refused, Requested
from ai_cloud.drop_ins.api import DropIns

log = logging.getLogger(__name__)


class AllConversations:
    def __init__(self, conversation: ConversationModule, drop_ins: DropIns) -> None:
        self._conversation = conversation
        self._drop_ins = drop_ins

    async def open(self, requested: Requested) -> Opened | Refused:
        """A device asks for a conversation: the conversation module opens it, but under an
        identifier that names a Drop In, whose room it would name too."""
        if await self._drop_ins.held([requested.conversation]):
            log.warning(
                "a device asked for a conversation under a Drop In's identifier",
                extra={"device": str(requested.device_id)},
            )
            return Refused(Code.UNAVAILABLE)
        return await self._conversation.open(requested)

    async def current(self, device_id: UUID) -> Held | None:
        held = await self._conversation.current(device_id)
        return held if held is not None else await self._drop_ins.current(device_id)

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        # Each module knows its own: an identifier names one conversation, whichever opened
        # it.
        return await self._drop_ins.held(conversations) | await self._conversation.held(
            conversations
        )

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        # Each ends the conversation if it holds it, and does nothing otherwise.
        await self._conversation.ended(device_id, conversation, reason)
        await self._drop_ins.ended(device_id, conversation, reason)

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        await self._conversation.end(device_id, conversation, reason)
        await self._drop_ins.end(device_id, conversation, reason)

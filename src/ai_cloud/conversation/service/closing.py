# SPDX-License-Identifier: MIT
"""How the cloud closes the room of a conversation that ended
(docs/decisions/0032-the-agent-process.md, decision 5)."""

import asyncio
from contextlib import suppress
from uuid import UUID

from ai_cloud.conversation.ports import Rooms
from ai_cloud.conversation.settings import ConversationSettings
from ai_cloud.devices.api import device_identity


async def close_once_left(
    settings: ConversationSettings, rooms: Rooms, conversation_id: UUID, device_id: UUID
) -> None:
    """Close the room of ``conversation_id`` once ``device_id`` left it, or after
    ``leave_timeout``: a device of the cloud link 3.18 or before, whose room closes before the
    end came to it on its control channel, takes its media for lost, and tells the person so; one
    of 3.19 waits for the end (The room)."""
    room, device = str(conversation_id), device_identity(device_id)
    with suppress(TimeoutError):
        async with asyncio.timeout(settings.leave_timeout):
            while await rooms.joined(room, device):
                await asyncio.sleep(settings.leave_poll_interval)
    await rooms.close_room(room)

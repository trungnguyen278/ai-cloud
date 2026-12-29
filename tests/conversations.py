# SPDX-License-Identifier: MIT
"""The conversations that the cloud holds with devices, as the devices' ``Conversations`` port
gives them, for tests that reach no database: none held unless a test says so, and none
opened unless it says how."""

from collections.abc import Collection
from uuid import UUID

from ai_cloud.devices.domain.conversations import Opened, Refused, Requested
from ai_cloud.devices.domain.link import Code
from ai_cloud.devices.domain.model import Held


class Conversations:
    """``kept`` has each end that the sessions kept, as (device, conversation, reason);
    ``requested``, each conversation that they asked to open, which ``answer`` answers, or
    fails if it is an exception; ``holds``, the conversation that the cloud holds with each
    device."""

    def __init__(self) -> None:
        self.kept: list[tuple[UUID, UUID, str]] = []
        self.requested: list[Requested] = []
        self.answer: Opened | Refused | Exception = Refused(Code.UNAVAILABLE)
        self.holds: dict[UUID, Held] = {}

    async def open(self, requested: Requested) -> Opened | Refused:
        self.requested.append(requested)
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, Opened):
            # As the conversation module does, it holds the one it opens, started.
            self.holds[requested.device_id] = Held(requested.conversation, True, drop_in=False)
        return self.answer

    async def current(self, device_id: UUID) -> Held | None:
        return self.holds.get(device_id)

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        # Those it holds, which have not ended; it knows no other.
        holding = {held.conversation for held in self.holds.values()}
        return {conversation: None for conversation in conversations if conversation in holding}

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        self.kept.append((device_id, conversation, reason))
        self._let_go(device_id, conversation)

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        self.kept.append((device_id, conversation, reason))
        self._let_go(device_id, conversation)

    def _let_go(self, device_id: UUID, conversation: UUID) -> None:
        held = self.holds.get(device_id)
        if held is not None and held.conversation == conversation:
            del self.holds[device_id]

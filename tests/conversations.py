# SPDX-License-Identifier: MIT
"""The conversations that the cloud holds with devices, as the devices' ``Conversations`` port
gives them, for tests that reach no database: none, as no module opens one there."""

from collections.abc import Collection
from uuid import UUID

from ai_cloud.devices.domain.model import Held


class Conversations:
    """No conversation held; ``kept`` has each end that the sessions kept, as (device,
    conversation, reason)."""

    def __init__(self) -> None:
        self.kept: list[tuple[UUID, UUID, str]] = []

    async def current(self, device_id: UUID) -> Held | None:
        return None

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        return {}

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        self.kept.append((device_id, conversation, reason))

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        self.kept.append((device_id, conversation, reason))

# SPDX-License-Identifier: MIT
"""The conversations' domain events, which their outbox carries to the worker
(docs/decisions/0009-domain-events.md)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Self
from uuid import UUID


@dataclass(frozen=True)
class ConversationEnded:
    """A conversation ended: its room closes, which the agent leaves, and the session of its
    device, wherever a replica holds it, sends its end, if the cloud ended it."""

    TYPE: ClassVar[str] = "conversation.conversation.ended.v1"

    conversation_id: UUID
    device_id: UUID

    @property
    def subject(self) -> str:
        return str(self.conversation_id)

    def data(self) -> dict[str, Any]:
        return {"conversation_id": str(self.conversation_id), "device_id": str(self.device_id)}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(conversation_id=UUID(data["conversation_id"]), device_id=UUID(data["device_id"]))

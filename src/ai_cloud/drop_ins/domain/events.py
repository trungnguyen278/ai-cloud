# SPDX-License-Identifier: MIT
"""Drop In's domain events, which its outbox carries to the worker
(docs/decisions/0009-domain-events.md)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Self
from uuid import UUID


@dataclass(frozen=True)
class DropInEnded:
    """A Drop In ended, or its device refused it: its room closes, and the session of its
    device, wherever a replica holds it, sends its end, if the cloud ended it."""

    TYPE: ClassVar[str] = "drop_ins.drop_in.ended.v1"

    drop_in_id: UUID
    device_id: UUID

    @property
    def subject(self) -> str:
        return str(self.drop_in_id)

    def data(self) -> dict[str, Any]:
        return {"drop_in_id": str(self.drop_in_id), "device_id": str(self.device_id)}

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(drop_in_id=UUID(data["drop_in_id"]), device_id=UUID(data["device_id"]))

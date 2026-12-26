# SPDX-License-Identifier: MIT
"""The devices' domain events, which their outbox carries to the worker
(docs/decisions/0009-domain-events.md)."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar, Self
from uuid import UUID


@dataclass(frozen=True)
class DeviceRemoved:
    """A device left its home, removed in the app, by its leave, or with its home: what the
    other modules keep of it under the registration ``registered`` goes (the cloud link,
    leave: "deletes what it keeps of the device"). A registration of the device that came
    since is another, which keeps what is its own."""

    TYPE: ClassVar[str] = "devices.device.removed.v1"

    device_id: UUID
    home_id: UUID
    registered: datetime

    @property
    def subject(self) -> str:
        return str(self.device_id)

    def data(self) -> dict[str, Any]:
        return {
            "device_id": str(self.device_id),
            "home_id": str(self.home_id),
            "registered": self.registered.isoformat(),
        }

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Self:
        """The event that ``data``, as ``data()`` wrote it, holds."""
        return cls(
            device_id=UUID(data["device_id"]),
            home_id=UUID(data["home_id"]),
            registered=datetime.fromisoformat(data["registered"]),
        )

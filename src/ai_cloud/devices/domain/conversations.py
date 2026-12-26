# SPDX-License-Identifier: MIT
"""A conversation that a device asks for, as the module that opens it takes it, and what the
cloud answers (the cloud link, Conversations, Opening one; docs/decisions/0031-conversations.md).
"""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from ai_cloud.devices.domain.link import Code


@dataclass(frozen=True)
class Requested:
    """What a device's conversation.request asks, with what its session knows of it then."""

    # The device's identifier for it, which names its room.
    conversation: UUID
    device_id: UUID
    home_id: UUID
    # The registration that the session holds under: the conversation goes with it.
    registered: datetime
    # What opened it on the device: wake_word, touch or button, or a code of a newer minor.
    trigger: str
    # The device's snapshot (IO-4): its battery, in percent, and whether it charges, each None
    # when unknown.
    battery: float | None
    charging: bool | None
    # Its time zone, and its languages in its owner's order, as its session last heard them.
    time_zone: str
    languages: tuple[str, ...]


@dataclass(frozen=True)
class Opened:
    """A conversation that the cloud opened: its room's server, and the device's token for it,
    a secret that no log shows (SEC-5)."""

    url: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Refused:
    """Why the cloud opens no conversation: limit_reached or unavailable, and, if it knows,
    the seconds before the device may ask again."""

    code: Code
    retry_after: float | None = None


def device_identity(device_id: UUID) -> str:
    """The device's identity in a conversation's room (docs/decisions/0021-livekit-rooms.md,
    decision 4)."""
    return f"device-{device_id}"

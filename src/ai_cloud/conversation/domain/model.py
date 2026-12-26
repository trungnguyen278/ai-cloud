# SPDX-License-Identifier: MIT
"""A conversation, as the cloud keeps it from its opening until it goes: under way until it
ends, then kept ``ended_retention``, for the device's session to read why it ended
(docs/decisions/0031-conversations.md, decision 1)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True)
class Conversation:
    # The device's identifier for it, which names its room.
    id: UUID
    home_id: UUID
    device_id: UUID
    # The registration that bound the device into its home as it asked: what it keeps goes
    # with it (the cloud link, leave).
    registered: datetime
    # What the device's conversation.request said: what opened it, and the device's snapshot
    # (IO-4), its battery in percent and whether it charges, each None when unknown.
    trigger: str
    battery: float | None
    charging: bool | None
    # The device's time zone, and its languages in its owner's order, as its session heard
    # them as it asked: the agent's, for the conversation's length.
    time_zone: str
    languages: tuple[str, ...]
    # When the cloud opened it, and when and why it ended: a reason of the cloud link's
    # conversation.end.
    create_time: datetime
    end_time: datetime | None = None
    end_reason: str | None = None

# SPDX-License-Identifier: MIT
"""A Drop In, as the cloud keeps it (the app API 1.17, Dropping in; the cloud link 3.15, Drop
In; docs/decisions/0021-livekit-rooms.md).

A Drop In is a conversation of the cloud link, which the cloud opens on a device for a person
of its home, and whose identifier is the conversation's, and its room's name. It is pending
until the device joins its room, and under way then until it ends: a record, from then on, of
who listened to which device, when, and why it ended, with nothing heard or said. One that
ended before its device joined is none: the device took none, and no one sees it, but the
cloud keeps it for ``unstarted_retention``, for the device's session to read why it ended.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class State(StrEnum):
    # The cloud asked the device to join, and it has not yet.
    PENDING = "pending"
    # The device joined: it is under way.
    LIVE = "live"
    # It ended, once under way: a record.
    ENDED = "ended"
    # It ended before the device joined, or its record was deleted: no record, but its end,
    # which the device's session reads until the sweep forgets it.
    UNSTARTED = "unstarted"


@dataclass(frozen=True)
class DropIn:
    id: UUID
    home_id: UUID
    device_id: UUID
    # The device's name then, if it had one, and the person's in the home.
    device_name: str | None
    member_id: UUID
    display_name: str
    create_time: datetime
    # When the device joined, and when and why it ended: a reason of the cloud link's
    # conversation.end.
    start_time: datetime | None
    end_time: datetime | None
    end_reason: str | None

    @property
    def state(self) -> State:
        if self.start_time is None:
            return State.PENDING if self.end_time is None else State.UNSTARTED
        return State.LIVE if self.end_time is None else State.ENDED


@dataclass(frozen=True)
class Asked:
    """Who asks for a Drop In: the account and the session of their app, whose end ends it,
    and their Idempotency-Key, for their retries."""

    account_id: UUID
    session_id: UUID
    idempotency_key: UUID
    fingerprint: bytes


@dataclass(frozen=True)
class Retried:
    """The Drop In that a retry gets, and the fingerprint of the request that the key first
    came with."""

    drop_in: DropIn
    fingerprint: bytes


@dataclass(frozen=True)
class Principal:
    """Who a request's access token speaks for: an account, in one of its sessions, whose
    end ends the Drop Ins it asked for."""

    account_id: UUID
    session_id: UUID


@dataclass(frozen=True)
class Media:
    """The person's own way into a Drop In's room: a token that no side logs or keeps."""

    url: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class Started:
    """A Drop In, as a request to start it answers: with the person's media while it lasts."""

    drop_in: DropIn
    media: Media | None


@dataclass(frozen=True)
class Person:
    """An account's person in a home, as a Drop In names them."""

    member_id: UUID
    display_name: str
    # Whether they may end and read every Drop In of the home: its owner and its admins.
    manages: bool
    # Whether they own the home, and alone delete its records (PRIV-4).
    owns: bool


def device_identity(device_id: UUID) -> str:
    """The device's identity in a Drop In's room (docs/decisions/0021-livekit-rooms.md)."""
    return f"device-{device_id}"


def person_identity(member_id: UUID) -> str:
    """The person's identity in a Drop In's room, which the device lets alone hear it (the
    cloud link 3.15, Drop In: "person-01a1a592-…")."""
    return f"person-{member_id}"

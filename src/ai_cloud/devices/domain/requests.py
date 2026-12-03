# SPDX-License-Identifier: MIT
"""The owner's update requests, which the cloud relays to the device's session wherever a
replica holds it, and their answers, without I/O (the cloud link 3.9, Update requests; the
app API 1.11, Updating a device; docs/decisions/0015-update-notices-and-requests.md).

The app asks the replica that it reaches; the presence names the connection that holds the
device's session, on whichever replica. The request goes to every replica, and the one that
holds that connection sends it in the session, numbered, then sends the device's answer back
to the replica that asked, which answers the app. A replica that does not hear the answer
within ``device_answer_timeout`` stops waiting: the device's answer, should it come later,
still sets its updates, as every ``device.changed`` does.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

# The types of the requests (Update requests).
INSTALL = "update.install"
CANCEL = "update.cancel"
CONFIGURE = "update.configure"
TYPES = frozenset({INSTALL, CANCEL, CONFIGURE})


class Reply(StrEnum):
    """How an update request ended, as the replica that asked learns it."""

    # The device answered with device.changed, whose update the registry now holds.
    CHANGED = "changed"
    # The device refused it (Errors): the app API names these codes alike.
    UPDATE_UNAVAILABLE = "update_unavailable"
    UPDATE_IN_PROGRESS = "update_in_progress"
    UNKNOWN_CHANNEL = "unknown_channel"
    # The device does not take it: it answered not_supported, or its session takes no
    # request, of 3.8 or earlier, or without update.
    UNSUPPORTED = "unsupported"
    # The connection that the presence named holds no session that can take it now: it has
    # not started yet, or it ends.
    NOT_CONNECTED = "not_connected"
    # The device answered with another error, or the cloud could not keep its answer.
    FAILED = "failed"


# The device's error codes that answer a request (Errors, since 3.9), as the reply they give.
_REFUSALS = {
    "update_unavailable": Reply.UPDATE_UNAVAILABLE,
    "update_in_progress": Reply.UPDATE_IN_PROGRESS,
    "unknown_channel": Reply.UNKNOWN_CHANNEL,
    "not_supported": Reply.UNSUPPORTED,
}


def refused(code: str) -> Reply:
    """The reply to a request that the device answered with ``error`` ``code``: any code
    that the requests do not name is a failure, as a code that a side does not know is
    ``internal`` (Errors)."""
    return _REFUSALS.get(code, Reply.FAILED)


@dataclass(frozen=True)
class UpdateRequest:
    """A request, as the cloud sends it to the device: its type, and its fields."""

    type: str
    # The version to install, or whose install to cancel.
    version: str | None = None
    # With update.configure: automatic updates on or off, and the channel to follow.
    automatic: bool | None = None
    channel: str | None = None

    def message(self) -> dict[str, Any]:
        """The request as the session sends it, before its number."""
        fields = (
            ("version", self.version),
            ("automatic", self.automatic),
            ("channel", self.channel),
        )
        return {"type": self.type} | {name: value for name, value in fields if value is not None}


@dataclass(frozen=True)
class Relayed:
    """A request on its way to the replica that holds the device's session."""

    # Its own identifier, which its answer names.
    id: UUID
    device_id: UUID
    # The connection that holds the session, as the presence named it.
    connection: UUID
    request: UpdateRequest
    # Where the answer goes: the replica that asked.
    asker: UUID


@dataclass(frozen=True)
class Answered:
    """A request's answer, on its way back to the replica that asked."""

    id: UUID
    reply: Reply

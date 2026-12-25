# SPDX-License-Identifier: MIT
"""The requests that the cloud relays to the device's session wherever a replica holds it,
and their answers, without I/O: the owner's update requests (the cloud link 3.9, Update
requests; the app API 1.11, Updating a device; docs/decisions/0015-update-notices-and-requests.md),
the Drop In's setting, which the cloud relays as one (the cloud link 3.15, Drop In; the app API
1.17, Dropping in; ai-platform's ADR-0027, decision 2), a Drop In's conversation.start,
which the device answers only to refuse it: it joins the room otherwise, and a request to open
set-up, which the cloud relays as an update request (the cloud link 3.16, Opening set-up; the
app API 1.19, Opening set-up; ai-platform's ADR-0029).

The app asks the replica that it reaches; the presence names the connection that holds the
device's session, on whichever replica. The request goes to every replica, and the one that
holds that connection sends it in the session, numbered, then sends the device's answer back
to the replica that asked, which answers the app. A replica that does not hear the answer
within ``device_answer_timeout`` stops waiting: the device's answer, should it come later,
still sets what it reports, as every ``device.changed`` does.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from ai_cloud.devices.domain.link import CONVERSATION_START, LIVEKIT

# The types of the requests (Update requests; Drop In; Opening set-up).
INSTALL = "update.install"
CANCEL = "update.cancel"
CONFIGURE = "update.configure"
DROP_IN_CONFIGURE = "drop_in.configure"
SETUP_OPEN = "setup.open"
# The field that the device.changed answering each type carries, which schema.json takes there:
# update, for an update request, drop_in, for drop_in.configure, and setup, for setup.open
# (device.changed). No device.changed answers a conversation.start.
_ANSWERS = {
    INSTALL: "update",
    CANCEL: "update",
    CONFIGURE: "update",
    DROP_IN_CONFIGURE: "drop_in",
    SETUP_OPEN: "setup",
    CONVERSATION_START: None,
}
TYPES = frozenset(_ANSWERS)


class Reply(StrEnum):
    """How a request ended, as the replica that asked learns it."""

    # The device answered with device.changed, whose update, drop_in or setup the registry now
    # holds.
    CHANGED = "changed"
    # The device refused it (Errors): the app API names these codes alike.
    UPDATE_UNAVAILABLE = "update_unavailable"
    UPDATE_IN_PROGRESS = "update_in_progress"
    UNKNOWN_CHANNEL = "unknown_channel"
    # The device refused a Drop In: its privacy class, its setting or its mute does not allow
    # it, which it does not tell apart; or it is in another conversation (Drop In).
    NOT_ALLOWED = "not_allowed"
    BUSY = "busy"
    # The device does not take it: it answered not_supported, or its session takes no such
    # request: an update request in one of 3.8 or earlier, or without update, drop_in.configure
    # in one of 3.14 or earlier, or without drop_in, a Drop In's conversation.start in a
    # session without conversations too, and setup.open in one of 3.15 or earlier, or without
    # setup.
    UNSUPPORTED = "unsupported"
    # The connection that the presence named holds no session that can take it now: it has
    # not started yet, or it ends.
    NOT_CONNECTED = "not_connected"
    # The device answered with another error, or with a device.changed without the field that
    # answers the request, or the cloud could not keep its answer.
    FAILED = "failed"


# The device's error codes that answer each type of request (Errors: since 3.9, since 3.15 for
# drop_in.configure and a Drop In, and since 3.16 for setup.open), as the reply they give.
_UPDATE_REFUSALS = {
    "update_unavailable": Reply.UPDATE_UNAVAILABLE,
    "update_in_progress": Reply.UPDATE_IN_PROGRESS,
    "unknown_channel": Reply.UNKNOWN_CHANNEL,
    "not_supported": Reply.UNSUPPORTED,
}
_REFUSALS = {
    INSTALL: _UPDATE_REFUSALS,
    CANCEL: _UPDATE_REFUSALS,
    CONFIGURE: _UPDATE_REFUSALS,
    DROP_IN_CONFIGURE: {"not_supported": Reply.UNSUPPORTED},
    SETUP_OPEN: {"not_supported": Reply.UNSUPPORTED},
    CONVERSATION_START: {
        "not_allowed": Reply.NOT_ALLOWED,
        "busy": Reply.BUSY,
        "not_supported": Reply.UNSUPPORTED,
    },
}


def refused(request_type: str, code: str) -> Reply:
    """The reply to a request of ``request_type`` that the device answered with ``error``
    ``code``: any code that its type does not name is a failure, as a code that a side does not
    know is ``internal`` (Errors)."""
    return _REFUSALS[request_type].get(code, Reply.FAILED)


@dataclass(frozen=True)
class ConversationStart:
    """What a Drop In's conversation.start carries: the conversation, which names its room;
    the device's way into the room, a token for it alone; and the person who drops in, whom
    the device lets alone hear it (Drop In). The token is a secret, which no log shows
    (SEC-5)."""

    conversation: UUID
    url: str
    token: str = field(repr=False)
    identity: str
    name: str

    def fields(self) -> dict[str, Any]:
        """Its fields, as the message carries them: the device listens, which a Drop In asks."""
        return {
            "conversation": str(self.conversation),
            "listen": True,
            "media": {LIVEKIT: {"url": self.url, "token": self.token}},
            "drop_in": {"identity": self.identity, "name": self.name},
        }

    @classmethod
    def read(cls, message: dict[str, Any]) -> ConversationStart:
        """The start that ``message``, as ``fields`` wrote it, carries; ``ValueError`` (or the
        ``KeyError`` or ``TypeError`` of a message that is not one) otherwise."""
        media = message["media"][LIVEKIT]
        person = message["drop_in"]
        said = (media["url"], media["token"], person["identity"], person["name"])
        if not all(isinstance(value, str) for value in said):
            raise ValueError("not a conversation.start")
        url, token, identity, name = said
        return cls(UUID(message["conversation"]), url, token, identity, name)


@dataclass(frozen=True)
class DeviceRequest:
    """A request, as the cloud sends it to the device: its type, and its fields."""

    type: str
    # The version to install, or whose install to cancel.
    version: str | None = None
    # With update.configure: automatic updates on or off, and the channel to follow.
    automatic: bool | None = None
    channel: str | None = None
    # With drop_in.configure: the Drop In's setting.
    on: bool | None = None
    # With conversation.start: the Drop In that it opens.
    start: ConversationStart | None = None

    @property
    def answer(self) -> str | None:
        """The field that the device.changed answering it carries: ``update``, ``drop_in`` or
        ``setup``; None for a conversation.start, which none answers."""
        return _ANSWERS[self.type]

    def message(self) -> dict[str, Any]:
        """The request as the session sends it, before its number."""
        fields = (
            ("version", self.version),
            ("automatic", self.automatic),
            ("channel", self.channel),
            ("on", self.on),
        )
        said = {"type": self.type} | {name: value for name, value in fields if value is not None}
        return said if self.start is None else said | self.start.fields()


@dataclass(frozen=True)
class Relayed:
    """A request on its way to the replica that holds the device's session."""

    # Its own identifier, which its answer names.
    id: UUID
    device_id: UUID
    # The connection that holds the session, as the presence named it.
    connection: UUID
    request: DeviceRequest
    # Where the answer goes: the replica that asked.
    asker: UUID


@dataclass(frozen=True)
class Replied:
    """How a request ended, and whether the device was asked: a session sends nothing when it
    cannot take the request, and gives its own reply at once, ``not_connected``,
    ``unsupported`` or ``busy``. A request that the device was not asked does not count
    against the rates of the requests relayed (the app API 1.22, How often a device is
    asked)."""

    reply: Reply
    sent: bool


@dataclass(frozen=True)
class Answered:
    """A request's answer, on its way back to the replica that asked."""

    id: UUID
    replied: Replied

# SPDX-License-Identifier: MIT
"""The conversations' table of the configuration, ``[conversation]`` (config/base.toml;
docs/decisions/0031-conversations.md)."""

from typing import Annotated, Self

from pydantic import Field, model_validator

from ai_cloud.shared.config import Settings


class ConversationSweeps(Settings):
    # Seconds between two of each of the worker's sweeps (docs/decisions/0016-sweeps.md).
    #
    # Of the conversations that nothing holds any more: on a device that its home no longer
    # holds, or in a room that LiveKit closed.
    orphans: Annotated[float, Field(gt=0)]
    # Of those that ended, once past ended_retention.
    ended: Annotated[float, Field(gt=0)]


class ConversationSettings(Settings):
    # The name under which the agent registers with LiveKit, and which the cloud dispatches to
    # each conversation's room as it makes it.
    agent_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
    # Seconds an opening waits for LiveKit to make its conversation's room: it then ends the
    # conversation error, and answers its device unavailable. Less than the device waits for
    # the answer.
    room_timeout: Annotated[float, Field(gt=0)]
    # Seconds within which an opening makes its conversation's room, once it stored the
    # conversation: the orphans sweep leaves a younger one alone, whose room may not be open
    # yet. More than room_timeout, as the check below says.
    opening_time: Annotated[float, Field(gt=0)]
    # Seconds the cloud keeps a conversation once it ended: for the device's session to read
    # why it ended, should the device name it in its next hello.
    ended_retention: Annotated[float, Field(gt=0)]
    sweeps: ConversationSweeps

    @model_validator(mode="after")
    def _rooms_open_within_their_opening_time(self) -> Self:
        if self.opening_time <= self.room_timeout:
            # Otherwise the sweep would end a conversation whose room is still being made.
            raise ValueError("opening_time must be longer than room_timeout")
        return self

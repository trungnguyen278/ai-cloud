# SPDX-License-Identifier: MIT
"""The conversations' table of the configuration, ``[conversation]`` (config/base.toml;
docs/decisions/0031-conversations.md, docs/decisions/0032-the-agent-process.md)."""

from typing import Annotated, Literal, Self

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


class RoomSettings(Settings):
    # Seconds the agent waits for what the device heard before the agent came, once it took
    # the device's microphone, before it goes on without.
    pre_connect_timeout: Annotated[float, Field(gt=0)]
    # Seconds of its voice that the agent gives LiveKit ahead of what is playing.
    voice_buffer: Annotated[float, Field(gt=0, le=1)]


class EchoSettings(Settings):
    # The engine that says back what it hears: it tells speech from silence by how loud it is.
    #
    # The root mean square, of the largest that a sample holds, from which a sound is speech.
    level: Annotated[float, Field(gt=0, lt=1)]
    # Seconds of silence that end a speech.
    silence: Annotated[float, Field(gt=0)]
    # Seconds of a speech below which it is noise, which the engine answers nothing.
    shortest: Annotated[float, Field(gt=0)]
    # Seconds of a speech that the engine says back at most: its last.
    longest: Annotated[float, Field(gt=0)]
    # Its answer_wait: seconds from the end of a speech to its answer, at most.
    answer_wait: Annotated[float, Field(gt=0)]


class ConversationSettings(Settings):
    # What hears the conversations and answers them.
    engine: Literal["echo"]
    # The name under which the agent registers with LiveKit, and which the cloud dispatches to
    # each conversation's room as it makes it.
    agent_name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
    # Seconds the whole of an opening may take, from storing its conversation to LiveKit's
    # making its room: it then ends the conversation error, and answers its device
    # unavailable. Less than the device waits for the answer.
    open_timeout: Annotated[float, Field(gt=0)]
    # Seconds within which an opening makes its conversation's room, once it stored the
    # conversation: the orphans sweep leaves a younger one alone, whose room may not be open
    # yet. More than open_timeout, as the check below says.
    opening_time: Annotated[float, Field(gt=0)]
    # Seconds the cloud keeps a conversation once it ended: for the device's session to read
    # why it ended, should the device name it in its next hello.
    ended_retention: Annotated[float, Field(gt=0)]
    # Seconds the cloud waits for the device to leave the room of a conversation that ended,
    # before it closes the room.
    leave_timeout: Annotated[float, Field(gt=0)]
    # Seconds between two looks at whether it did.
    leave_poll_interval: Annotated[float, Field(gt=0)]
    sweeps: ConversationSweeps
    room: RoomSettings
    echo: EchoSettings

    @model_validator(mode="after")
    def _rooms_open_within_their_opening_time(self) -> Self:
        if self.opening_time <= self.open_timeout:
            # Otherwise the sweep would end a conversation whose room is still being made.
            raise ValueError("opening_time must be longer than open_timeout")
        return self

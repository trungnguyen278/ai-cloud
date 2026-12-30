# SPDX-License-Identifier: MIT
"""The conversations' table of the configuration, ``[conversation]`` (config/base.toml;
docs/decisions/0031-conversations.md, docs/decisions/0032-the-agent-process.md)."""

from collections.abc import Mapping
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from ai_cloud.shared.config import Settings
from ai_cloud.shared.secrets import read_optional_secret

GEMINI_API_KEY_ENV = "AI_CLOUD_GEMINI_API_KEY"
# What the agent says of a deployment where ``model_key`` finds none, in its log and its check.
NO_MODEL = f"no model is configured ({GEMINI_API_KEY_ENV}): the agent says back what it hears"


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


class GeminiSettings(Settings):
    # The engine of a Gemini Live model (docs/decisions/0017-voice-models.md).
    #
    # Where Google's API is, and its version.
    url: Annotated[str, Field(pattern=r"^https://[^/]+$")]
    version: Annotated[str, Field(pattern=r"^v[0-9][a-z0-9]*$")]
    # The model that holds the conversations; and the one that writes down speech, by which the
    # manual detection finds it.
    model: Annotated[str, Field(min_length=1)]
    transcriber: Annotated[str, Field(min_length=1)]
    # What finds where each speech begins and ends: the model itself, or the transcriber.
    detection: Literal["automatic", "manual"]
    # Seconds of silence that end a speech, for the model's own detection.
    silence: Annotated[float, Field(gt=0)]
    # Its answer_wait: seconds from the end of a speech to its model's first output, at most.
    answer_wait: Annotated[float, Field(gt=0)]
    # The voice's name, one of Google's.
    voice: Annotated[str, Field(min_length=1)]
    # Google's code of each language, by its primary subtag (RFC 5646, section 2.2.1): the
    # model's, and the transcriber's, whose own differ.
    language_codes: dict[Annotated[str, Field(pattern=r"^[a-z]{2,3}$")], str]
    transcriber_language_codes: dict[Annotated[str, Field(pattern=r"^[a-z]{2,3}$")], str]
    # What the model is told of its part. {languages} are the device's, in its owner's order, and
    # {now} is its local time.
    instructions: Annotated[str, Field(min_length=1)]
    # Seconds of sound before the transcriber's first words of a speech that belong to it, for
    # the manual detection.
    lead: Annotated[float, Field(gt=0)]
    # Seconds after which a session of the transcriber gives way to another.
    transcriber_life: Annotated[float, Field(gt=0)]
    # Seconds a session may take to open, and Google to answer its close.
    connect_timeout: Annotated[float, Field(gt=0)]
    close_timeout: Annotated[float, Field(gt=0)]
    # Seconds that a session is held for it to have lasted; the sessions that fail with none
    # between them that lasted, as the conversation ends; and the seconds before the one that
    # follows a session that did not last, which double each time, up to retry_delay_max.
    lasting: Annotated[float, Field(ge=0)]
    attempts: Annotated[int, Field(ge=1)]
    retry_delay: Annotated[float, Field(ge=0)]
    retry_delay_max: Annotated[float, Field(ge=0)]
    # Seconds before Google closes a session at which it is left, though something is under way.
    leave_margin: Annotated[float, Field(ge=0)]

    @field_validator("instructions")
    @classmethod
    def _instructions_name_what_there_is(cls, value: str) -> str:
        try:
            value.format(languages="", now="")
        except LookupError, ValueError:
            raise ValueError("may name {languages} and {now} alone, and {{ and }}") from None
        return value


class ConversationSettings(Settings):
    # What hears the conversations and answers them: gemini, or echo, which says back what it
    # hears, and which holds them too while the deployment has no key for gemini.
    engine: Literal["gemini", "echo"]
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
    # Seconds from the end of the person's speech within which they go on, once the model waits
    # for them to: their turn is dropped past them, unfinished (ai-platform's ADR-0036,
    # decision 1).
    input_wait: Annotated[float, Field(gt=0)]
    # Seconds from the model's silence on a speech within which it can say that it waits for the
    # person instead: the turn is dropped past them.
    verdict_wait: Annotated[float, Field(ge=0)]
    # Seconds that an engine may take to stop its answer, to drop a turn, or to let go of what
    # it holds: it failed past them.
    engine_timeout: Annotated[float, Field(gt=0)]
    sweeps: ConversationSweeps
    room: RoomSettings
    gemini: GeminiSettings
    echo: EchoSettings

    @model_validator(mode="after")
    def _rooms_open_within_their_opening_time(self) -> Self:
        if self.opening_time <= self.open_timeout:
            # Otherwise the sweep would end a conversation whose room is still being made.
            raise ValueError("opening_time must be longer than open_timeout")
        return self


def model_key(
    settings: ConversationSettings, environ: Mapping[str, str] | None = None
) -> str | None:
    """The key of the model that holds the conversations; None when the deployment has given
    none, or chose the echo engine, which holds them in both cases."""
    if settings.engine == "echo":
        return None
    return read_optional_secret(GEMINI_API_KEY_ENV, environ)

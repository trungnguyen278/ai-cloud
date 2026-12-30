# SPDX-License-Identifier: MIT
"""What an engine tells of a conversation as it hears it, whichever engine it is
(docs/decisions/0032-the-agent-process.md, decision 3): the person's speech, and the model's
answers. ``Turns`` makes the cloud link's turns and responses of it.

One model's turn is under way at most. What a model says between two of these, such as the
sound of its voice while its words are still being written, comes in the order that the
engine has it: no event waits for another. Once the person speaks again, nothing more comes of
an answer to what they said before, unless it is under way."""

import asyncio
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SpeechStarted:
    """The person started speaking."""


@dataclass(frozen=True)
class SpeechEnded:
    """The person stopped speaking, by the engine's clock (ai-platform's ADR-0026, decision
    1.2). Whether they had finished, the model judges. Told again of the same speech when the
    engine lost the model that judged it, and as it asks another: its wait begins anew."""


@dataclass(frozen=True)
class Heard:
    """Words of the person's last speech, as they are written down: ``text`` alone, or none
    when it held none; ``final`` with the last of them. ``language`` is their language, as a
    BCP 47 tag, once it is known. Where an engine's words come with no mark of their speech, those
    of the one before that come late are told as this one's."""

    text: str
    final: bool = False
    language: str | None = None


@dataclass(frozen=True)
class ToolCalled:
    """The model called a tool: it answers, though it says nothing yet."""


@dataclass(frozen=True)
class Voice:
    """A piece of the model's voice: 16-bit samples, one channel, at the engine's
    ``voice_rate``."""

    pcm: bytes


@dataclass(frozen=True)
class Said:
    """A piece of the text of what the model says."""

    text: str


@dataclass(frozen=True)
class Finished:
    """The model ended its turn, and says no more until it hears more, or a tool's result:
    Gemini's ``turnComplete``, unless its ``interactionStatus`` is ``IN_PROGRESS``. With no output
    since the person's speech, the model judged that it was not meant for it. It is never told
    while they speak, but of an answer: what it judged before, it judged too early."""


@dataclass(frozen=True)
class Waits:
    """The model ended its turn, and waits for the person to go on, in place of ``Finished``,
    or right after it: Gemini's ``waitingForInput``. With no output since their speech, that
    speech is not over: what they say next is of the same turn. An engine that lost its model
    tells it too, of a speech that nobody judged."""


@dataclass(frozen=True)
class Stopped:
    """The model stopped its answer as it heard the person speak: what it said that has not
    been played is not to be. No ``Finished`` follows."""


@dataclass(frozen=True)
class Goodbye:
    """The person ended the conversation in words, which the model understood: no answer is
    spoken (ai-platform's ADR-0026, decision 4)."""


@dataclass(frozen=True)
class LimitReached:
    """A budget or a quota ran out: the engine says no more."""


type SpeechEvent = (
    SpeechStarted
    | SpeechEnded
    | Heard
    | ToolCalled
    | Voice
    | Said
    | Finished
    | Waits
    | Stopped
    | Goodbye
    | LimitReached
)

# What the model says; and that it says no more.
_SAID = (ToolCalled, Voice, Said)
_ENDS = (Finished, Waits, Stopped)


def forget_output(events: asyncio.Queue[Any], *, ends: bool) -> None:
    """Take the model's output out of ``events``, where it waits: what it said before it heard
    that it was to stop. With ``ends``, that it says no more goes too: without them for a speech
    that is dropped, since they may be of the answer to one before, which would never end; its
    own end nothing. The rest stays, in its order."""
    output = (*_SAID, *_ENDS) if ends else _SAID
    for _ in range(events.qsize()):
        event = events.get_nowait()
        if not isinstance(event, output):
            events.put_nowait(event)

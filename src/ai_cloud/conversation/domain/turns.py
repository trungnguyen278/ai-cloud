# SPDX-License-Identifier: MIT
"""The turns and the responses of a conversation, as the agent tells the device of them (the
cloud link, Turns and responses), made of what its engine hears and says. The rules are
ai-platform's ADR-0026, decision 1:

- **each turn is closed:** taken, with ``turn.speech_end``, at the engine's first output of
  any kind after its speech, and then given one answer, though the model says nothing; or
  dropped, with ``turn.cancel``, when the engine ends its turn with no output, or gives none
  within its ``answer_wait`` of the end of the speech, or, once it waits for the person to go
  on, when they do not within ``input_wait`` of it. A new turn ends the one before, as if it
  had ended (SES-8);
- **a turn is dropped only before its answer,** and for its own words: ``not_for_device``
  when its transcript holds any, ``noise`` when it holds none. The engine's silence and the
  transcript come in no order, so the drop waits for both, ``answer_wait`` at the longest; and
  ``verdict_wait`` past the silence, since the engine can still say that it waits for the
  person. One that did is ``unfinished``, whatever its words (its ADR-0036, decision 1);
- **the conversation ends,** ``done``, when its first turn is dropped as
  ``not_for_device``: each one that the agent joins today is one that its device opened. A
  goodbye ends it ``user``, and a budget or a quota that ran out ``limit_reached``.

It holds what is under way, and does nothing itself: each event gives the steps to take, in
their order. Times are the seconds of one clock that only goes forward.
"""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from ai_cloud.conversation.domain.speech import (
    Finished,
    Goodbye,
    Heard,
    LimitReached,
    Said,
    SpeechEnded,
    SpeechEvent,
    SpeechStarted,
    Stopped,
    ToolCalled,
    Voice,
    Waits,
)


class DropReason(StrEnum):
    """Why the agent drops a turn, as its turn.cancel says."""

    # Its transcript holds no words.
    NOISE = "noise"
    # It holds words, which the engine did not take as meant for the device.
    NOT_FOR_DEVICE = "not_for_device"
    # The model waited for the person to go on, and they did not.
    UNFINISHED = "unfinished"


class Outcome(StrEnum):
    """Why the agent ends a conversation, as its conversation.end says (the cloud link,
    Ending)."""

    # The device opened it with speech that was not meant for it.
    DONE = "done"
    # The person said goodbye.
    USER = "user"
    # A budget or a quota ran out.
    LIMIT_REACHED = "limit_reached"


@dataclass(frozen=True)
class TurnStarted:
    turn: UUID


@dataclass(frozen=True)
class TurnTaken:
    """The person finished speaking, and the agent answers."""

    turn: UUID


@dataclass(frozen=True)
class TurnDropped:
    """The agent answers nothing: the engine says nothing more of the turn."""

    turn: UUID
    reason: DropReason


@dataclass(frozen=True)
class AnswerStarted:
    response: UUID
    # The turn that it answers; None when no turn asked for it.
    turn: UUID | None
    language: str


@dataclass(frozen=True)
class AnswerSaid:
    """A piece of the answer's text."""

    response: UUID
    text: str


@dataclass(frozen=True)
class AnswerVoiced:
    """A piece of the answer's voice."""

    response: UUID
    pcm: bytes


@dataclass(frozen=True)
class AnswerEnded:
    """The answer holds no more: it ends once it is played."""

    response: UUID


@dataclass(frozen=True)
class AnswersStopped:
    """What the agent says, and has not played, is not to be played."""


@dataclass(frozen=True)
class ConversationOver:
    """The agent ends the conversation."""

    reason: Outcome


type Step = (
    TurnStarted
    | TurnTaken
    | TurnDropped
    | AnswerStarted
    | AnswerSaid
    | AnswerVoiced
    | AnswerEnded
    | AnswersStopped
    | ConversationOver
)


@dataclass
class _Turn:
    """A turn that the agent announced, and has not closed."""

    id: UUID
    # Whether it is the conversation's first.
    first: bool
    # Whether its speech lasts: no output is its answer until it ends.
    speaking: bool = True
    # When the person last stopped speaking.
    ended: float = 0.0
    # Whether the model waits for the person to go on.
    waits: bool = False
    # When the model ended its turn with no output since the speech.
    silent: float | None = None
    # What its transcript holds so far, and whether it is whole.
    words: bool = False
    transcribed: bool = False

    @property
    def reason(self) -> DropReason:
        if self.waits:
            return DropReason.UNFINISHED
        return DropReason.NOT_FOR_DEVICE if self.words else DropReason.NOISE


class Turns:
    """``languages`` are the device's, in its owner's order: an answer's is the one of them
    that the person last spoke, and the first until one is heard. ``answer_wait``, the
    engine's: the seconds, from the end of a speech, within which its model says something of
    it, or has judged it. ``input_wait``: those within which the person goes on, once the model
    waits for them to: from the end of their speech too, so that a model that says again that it
    waits does not wait longer. ``verdict_wait``: those from the model's silence on a speech
    within which it can say that it waits instead."""

    def __init__(
        self,
        languages: Sequence[str],
        answer_wait: float,
        input_wait: float,
        verdict_wait: float,
        *,
        new_id: Callable[[], UUID] = uuid.uuid7,
    ) -> None:
        self._languages = tuple(languages)
        self._language = self._languages[0]
        self._answer_wait = answer_wait
        self._input_wait = input_wait
        self._verdict_wait = verdict_wait
        self._new_id = new_id
        self._first = True
        # The turn announced and not closed; the turn taken whose answer has not begun; and
        # the answer whose end has not come. A turn may start while an answer is under way.
        self._open: _Turn | None = None
        self._taken: UUID | None = None
        self._answer: UUID | None = None

    @property
    def deadline(self) -> float | None:
        """When ``expired`` is due: ``answer_wait`` past the end of the open turn's speech, or
        ``input_wait`` once the model waits for more of it; and before that, ``verdict_wait`` past
        the model's silence on it, once why it is silent is known."""
        turn = self._open
        if turn is None or turn.speaking:
            return None
        due = turn.ended + (self._input_wait if turn.waits else self._answer_wait)
        if turn.silent is not None and (turn.words or turn.transcribed):
            due = min(due, turn.silent + self._verdict_wait)
        return due

    def expired(self) -> list[Step]:
        """The deadline passed."""
        return [] if self._open is None else self._drop(self._open)

    @property
    def answering(self) -> bool:
        """Whether an answer is under way, whose end has not come."""
        return self._answer is not None

    def interrupted(self) -> list[Step]:
        """The model stops, as the person spoke over it: nothing more comes of what it was
        saying. A turn that was taken is answered though the model had said nothing yet."""
        unanswered = self._answer is None and self._taken is not None
        steps = self._answered() if unanswered else []
        self._answer = None
        return steps

    def after(self, event: SpeechEvent, now: float) -> list[Step]:
        """The steps that ``event`` asks for, at ``now``."""
        match event:
            case SpeechStarted():
                return self._started()
            case SpeechEnded():
                if self._open is not None:
                    self._open.speaking, self._open.ended = False, now
            case Heard():
                return self._heard(event)
            case ToolCalled():
                return self._take()
            case Voice(pcm):
                steps = self._begin()
                return [*steps, AnswerVoiced(self._answering(), pcm)]
            case Said(text):
                steps = self._begin()
                return [*steps, AnswerSaid(self._answering(), text)]
            case Finished():
                return self._finished(now)
            case Waits():
                return self._waits()
            case Stopped():
                return [AnswersStopped(), *self.interrupted()]
            case Goodbye():
                taken = [] if self._open is None else [TurnTaken(self._open.id)]
                return [*taken, AnswersStopped(), ConversationOver(Outcome.USER)]
            case LimitReached():
                return [ConversationOver(Outcome.LIMIT_REACHED)]
        return []

    def _started(self) -> list[Step]:
        turn = self._open
        if turn is not None and (turn.speaking or turn.waits):
            # The same turn goes on: its words are not all written down any more, and the model
            # has not heard it whole.
            turn.speaking, turn.waits, turn.transcribed = True, False, False
            return []
        self._open = _Turn(self._new_id(), self._first)
        self._first = False
        self._taken = None
        return [TurnStarted(self._open.id)]

    def _heard(self, heard: Heard) -> list[Step]:
        if heard.language is not None:
            self._language = _spoken(heard.language, self._languages) or self._language
        turn = self._open
        if turn is None:
            return []
        turn.words = turn.words or any(character.isalnum() for character in heard.text)
        turn.transcribed = turn.transcribed or heard.final
        return []

    def _waits(self) -> list[Step]:
        if self._answer is not None or self._taken is not None:
            # It waits for the person as it does after any answer.
            return self._answered()
        if self._open is not None and not self._open.speaking:
            self._open.waits, self._open.silent = True, None
        return []

    def _take(self) -> list[Step]:
        """The engine's output: the open turn's, unless it goes on with the answer to the one
        before, or the person still speaks, and it is late for a turn that is no more."""
        if self._open is None or self._open.speaking or self._answer is not None:
            return []
        self._taken, self._open = self._open.id, None
        return [TurnTaken(self._taken)]

    def _begin(self) -> list[Step]:
        if self._answer is not None:
            return []
        steps = self._take()
        self._answer = self._new_id()
        steps.append(AnswerStarted(self._answer, self._taken, self._language))
        self._taken = None
        return steps

    def _answering(self) -> UUID:
        assert self._answer is not None
        return self._answer

    def _finished(self, now: float) -> list[Step]:
        if self._answer is not None or self._taken is not None:
            return self._answered()
        turn = self._open
        if turn is not None and not turn.speaking and not turn.waits:
            # Of a speech that it has not heard whole, it says nothing.
            turn.silent = now
        return []

    def _answered(self) -> list[Step]:
        """The answer under way ends, or the turn that was taken is given one with nothing in
        it."""
        steps = self._begin()
        steps.append(AnswerEnded(self._answering()))
        self._answer = None
        return steps

    def _drop(self, turn: _Turn) -> list[Step]:
        self._open = None
        steps: list[Step] = [TurnDropped(turn.id, turn.reason)]
        if turn.first and turn.reason is DropReason.NOT_FOR_DEVICE:
            steps.append(ConversationOver(Outcome.DONE))
        return steps


def _spoken(tag: str, languages: Sequence[str]) -> str | None:
    """The one of ``languages`` that ``tag`` names: the same tag, or the first with its
    primary language, such as ``en`` for ``en-GB`` (RFC 5646, 2.2.1); case does not count
    (2.1.1)."""
    heard = tag.casefold()
    for language in languages:
        if language.casefold() == heard:
            return language
    primary = heard.partition("-")[0]
    for language in languages:
        if language.casefold().partition("-")[0] == primary:
            return language
    return None

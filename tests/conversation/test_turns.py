# SPDX-License-Identifier: MIT
"""The turns and the responses that the agent makes of what its engine hears and says: each
rule of ai-platform's ADR-0026, decision 1, which the cloud link's Turns and responses says
too."""

import itertools
from uuid import UUID

import pytest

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
from ai_cloud.conversation.domain.turns import (
    AnswerEnded,
    AnswerSaid,
    AnswersStopped,
    AnswerStarted,
    AnswerVoiced,
    ConversationOver,
    DropReason,
    Outcome,
    Step,
    TurnDropped,
    Turns,
    TurnStarted,
    TurnTaken,
)

# How long the tests' engine takes to say something of a speech, in seconds.
WAIT = 4.0
PCM = b"\x01\x00" * 8
SPEECH = (SpeechStarted(), SpeechEnded())


def number(count: int) -> UUID:
    return UUID(int=count)


class Talk:
    """What the turns make of a conversation's events, its identifiers numbered from 1 in the
    order that they were made, and its clock the count of the events, so that each speech
    ends at a time of its own."""

    def __init__(self, *languages: str) -> None:
        numbers = itertools.count(1)
        self.turns = Turns(languages or ("vi", "en"), WAIT, new_id=lambda: number(next(numbers)))
        self.now = 0.0

    def after(self, *events: SpeechEvent) -> list[Step]:
        """The steps of ``events``, one after the other."""
        steps: list[Step] = []
        for event in events:
            self.now += 1
            steps += self.turns.after(event, self.now)
        return steps


def test_a_turn_is_taken_at_the_first_output_and_answered_once() -> None:
    """d1.1: turn.start, turn.speech_end at the engine's first output of any kind after the
    speech, then one response."""
    talk = Talk()
    turn, answer = number(1), number(2)
    assert talk.after(*SPEECH) == [TurnStarted(turn)]
    assert talk.after(Voice(PCM)) == [
        TurnTaken(turn),
        AnswerStarted(answer, turn, "vi"),
        AnswerVoiced(answer, PCM),
    ]
    assert talk.turns.answering
    assert talk.after(Said("Nắng."), Voice(PCM), Finished()) == [
        AnswerSaid(answer, "Nắng."),
        AnswerVoiced(answer, PCM),
        AnswerEnded(answer),
    ]
    assert not talk.turns.answering
    # Each turn has its own.
    assert talk.after(*SPEECH, Said("28."), Finished()) == [
        TurnStarted(number(3)),
        TurnTaken(number(3)),
        AnswerStarted(number(4), number(3), "vi"),
        AnswerSaid(number(4), "28."),
        AnswerEnded(number(4)),
    ]


def test_a_tool_call_takes_the_turn_whose_answer_comes_later() -> None:
    """d1.1: a tool call is output; the turn's response starts with what the model says."""
    talk = Talk()
    assert talk.after(*SPEECH, ToolCalled()) == [TurnStarted(number(1)), TurnTaken(number(1))]
    # Another call, and the words of the speech, which may come late, change nothing of it.
    assert talk.after(ToolCalled(), Heard("turn it off", final=True, language="en")) == []
    assert talk.turns.deadline is None
    assert talk.after(Said("Done.")) == [
        AnswerStarted(number(2), number(1), "en"),
        AnswerSaid(number(2), "Done."),
    ]


def test_a_turn_taken_with_nothing_said_has_an_empty_answer() -> None:
    """d1.1: "each turn is closed": a tool called, and then nothing said, still answers."""
    talk = Talk()
    assert talk.after(*SPEECH, ToolCalled(), Finished()) == [
        TurnStarted(number(1)),
        TurnTaken(number(1)),
        AnswerStarted(number(2), number(1), "vi"),
        AnswerEnded(number(2)),
    ]


def test_an_answer_that_no_turn_asked_for_names_none() -> None:
    """The cloud link, response.start: turn is null for one that the cloud speaks first."""
    talk = Talk()
    assert talk.after(Said("Chào bạn."), Finished()) == [
        AnswerStarted(number(1), None, "vi"),
        AnswerSaid(number(1), "Chào bạn."),
        AnswerEnded(number(1)),
    ]
    # It is none of the next turn's.
    assert talk.after(*SPEECH, ToolCalled()) == [TurnStarted(number(2)), TurnTaken(number(2))]


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        (("pass the salt",), DropReason.NOT_FOR_DEVICE),
        (("đi",), DropReason.NOT_FOR_DEVICE),
        (("",), DropReason.NOISE),
        ((" ... ", "-"), DropReason.NOISE),
        (("...", "28"), DropReason.NOT_FOR_DEVICE),
    ],
)
def test_a_turn_that_the_engine_ends_in_silence_is_dropped_for_its_words(said, reason) -> None:
    """d1.3 and d1.4: noise when its transcript holds no words, not_for_device when it holds
    any; the transcript and the silence come in no order."""
    pieces = [Heard(each) for each in said[:-1]] + [Heard(said[-1], final=True)]
    for events in ([*pieces, Finished()], [Finished(), *pieces]):
        talk = Talk()
        # After a turn that was answered: a first turn's drop may end the conversation.
        talk.after(*SPEECH, Voice(PCM), Finished())
        assert talk.after(*SPEECH) == [TurnStarted(number(3))]
        assert talk.after(*events) == [TurnDropped(number(3), reason)]
        assert talk.turns.deadline is None
        assert talk.after(Finished()) == []


def test_a_silence_waits_for_the_transcript_until_the_deadline() -> None:
    """d1.4: nothing says whether the words come before the silence, so the drop waits for
    both; answer_wait at the longest, and then it is a noise's."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM), Finished(), *SPEECH)
    ended = talk.now
    assert talk.after(Finished(), Heard("")) == []
    assert talk.turns.deadline == ended + WAIT
    assert talk.turns.expired() == [TurnDropped(number(3), DropReason.NOISE)]
    assert talk.turns.deadline is None
    assert talk.turns.expired() == []


def test_a_silence_waits_for_no_more_words_once_there_are_some() -> None:
    """d1.4: any words make it a speech that was not for the device."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM), Finished(), *SPEECH, Heard("pass the"))
    assert talk.after(Finished()) == [TurnDropped(number(3), DropReason.NOT_FOR_DEVICE)]


def test_a_silence_before_the_speech_ended_judges_none_of_it() -> None:
    """It is the one that the model kept of what came before."""
    talk = Talk()
    talk.after(SpeechStarted(), Heard("pass the"))
    assert talk.after(Finished()) == []
    assert talk.after(SpeechEnded(), Voice(PCM))[0] == TurnTaken(number(1))


def test_a_speech_that_the_engine_says_nothing_of_is_dropped_at_the_deadline() -> None:
    """d1.2: answer_wait, from the end of the speech; none while the person speaks."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM), Finished(), SpeechStarted())
    assert talk.turns.deadline is None
    assert talk.after(Heard("bring the", final=False), SpeechEnded()) == []
    assert talk.turns.deadline == talk.now + WAIT
    # What says nothing of it moves no deadline.
    ended = talk.now
    assert talk.after(Heard(" chairs", final=True)) == []
    assert talk.turns.deadline == ended + WAIT
    assert talk.turns.expired() == [TurnDropped(number(3), DropReason.NOT_FOR_DEVICE)]


@pytest.mark.parametrize("late", [False, True], ids=["silence", "deadline"])
def test_the_first_turn_dropped_as_not_for_the_device_ends_the_conversation(late) -> None:
    """d1.5: the conversation that the device opened with speech that was not meant for it is
    done; a first turn that is a noise's, or a later one that is not for it, ends nothing."""
    talk = Talk()
    steps = talk.after(*SPEECH, Heard("so I told her", final=True))
    steps += talk.turns.expired() if late else talk.after(Finished())
    assert steps == [
        TurnStarted(number(1)),
        TurnDropped(number(1), DropReason.NOT_FOR_DEVICE),
        ConversationOver(Outcome.DONE),
    ]
    noise = Talk()
    assert noise.after(*SPEECH, Heard("", final=True), Finished()) == [
        TurnStarted(number(1)),
        TurnDropped(number(1), DropReason.NOISE),
    ]
    # The second is not the first, though the first was dropped.
    assert noise.after(*SPEECH, Heard("so I told her", final=True), Finished()) == [
        TurnStarted(number(2)),
        TurnDropped(number(2), DropReason.NOT_FOR_DEVICE),
    ]


def test_a_new_turn_takes_the_place_of_one_that_was_not_closed() -> None:
    """The cloud link, turn.start: "ends the one before it, as if it had ended"."""
    talk = Talk()
    # One whose engine had not judged it.
    talk.after(*SPEECH, Heard("one more", final=True))
    assert talk.after(SpeechStarted()) == [TurnStarted(number(2))]
    assert talk.turns.deadline is None
    # The words of the first are not the second's, nor is its silence, which comes as the
    # person speaks again.
    assert talk.after(Finished(), SpeechEnded()) == []
    assert talk.after(Heard("", final=True), Finished()) == [
        TurnDropped(number(2), DropReason.NOISE)
    ]
    # One that was taken and not answered: the answer is the new one's, once it is spoken.
    talk.after(*SPEECH, ToolCalled(), SpeechStarted())
    assert talk.after(Finished(), SpeechEnded()) == []
    assert talk.after(Voice(PCM)) == [
        TurnTaken(number(4)),
        AnswerStarted(number(5), number(4), "vi"),
        AnswerVoiced(number(5), PCM),
    ]


def test_a_model_that_waits_leaves_the_turn_open_for_the_rest() -> None:
    """d1.3: waitingForInput is no judgement; the turn goes on with the next speech, and is
    answered once."""
    talk = Talk()
    talk.after(*SPEECH, Heard("turn on the", final=True))
    assert talk.after(Waits()) == []
    assert talk.turns.deadline is None
    assert talk.after(SpeechStarted(), SpeechEnded()) == []
    assert talk.turns.deadline == talk.now + WAIT
    assert talk.after(Voice(PCM))[0] == TurnTaken(number(1))
    # With no turn open, it says nothing.
    assert talk.after(Finished(), Waits()) == [AnswerEnded(number(2))]


def test_the_rest_of_a_turn_that_waits_is_written_down_before_it_is_judged() -> None:
    talk = Talk()
    # A noise, of which the model wants more.
    talk.after(*SPEECH, Heard("", final=True), Waits(), *SPEECH)
    # Its silence waits for the words of the rest.
    assert talk.after(Finished()) == []
    assert talk.after(Heard("never mind", final=True)) == [
        TurnDropped(number(1), DropReason.NOT_FOR_DEVICE),
        ConversationOver(Outcome.DONE),
    ]


def test_a_speech_over_an_answer_is_a_turn_of_its_own() -> None:
    """d1.6: while an answer is under way, its output goes on with it, and closes no turn."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM))
    assert talk.after(SpeechStarted(), Voice(PCM), ToolCalled(), SpeechEnded(), Finished()) == [
        TurnStarted(number(3)),
        AnswerVoiced(number(2), PCM),
        AnswerEnded(number(2)),
    ]
    assert talk.turns.deadline is not None
    assert talk.after(Voice(PCM)) == [
        TurnTaken(number(3)),
        AnswerStarted(number(4), number(3), "vi"),
        AnswerVoiced(number(4), PCM),
    ]


def test_an_answer_that_the_engine_stops_has_no_end_of_its_own() -> None:
    """The cloud link, response.stop ends it."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM), SpeechStarted())
    assert talk.after(Stopped()) == [AnswersStopped()]
    assert not talk.turns.answering
    assert talk.after(SpeechEnded(), Voice(PCM)) == [
        TurnTaken(number(3)),
        AnswerStarted(number(4), number(3), "vi"),
        AnswerVoiced(number(4), PCM),
    ]


def test_an_interruption_leaves_no_turn_without_its_answer() -> None:
    """d1.1 holds though the model was stopped before it said a word: the turn that was taken
    has an answer with nothing in it."""
    for stop in (lambda talk: talk.after(Stopped())[1:], lambda talk: talk.turns.interrupted()):
        talk = Talk()
        talk.after(*SPEECH, ToolCalled())
        assert stop(talk) == [AnswerStarted(number(2), number(1), "vi"), AnswerEnded(number(2))]
        assert not talk.turns.answering
        # Its answer under way, or no turn taken: nothing to add.
        talk.after(*SPEECH, Voice(PCM))
        assert stop(talk) == []
        assert not talk.turns.answering
        assert stop(talk) == []
        talk.after(SpeechStarted())
        assert stop(talk) == []


def test_a_goodbye_ends_the_conversation_as_the_user_said() -> None:
    """d1.7 and d4: nothing more is spoken, and its turn is closed."""
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM), *SPEECH)
    assert talk.after(Goodbye()) == [
        TurnTaken(number(3)),
        AnswersStopped(),
        ConversationOver(Outcome.USER),
    ]
    # Though the engine took the turn already.
    called = Talk()
    called.after(*SPEECH, ToolCalled())
    assert called.after(Goodbye()) == [AnswersStopped(), ConversationOver(Outcome.USER)]


def test_a_limit_ends_the_conversation() -> None:
    talk = Talk()
    talk.after(*SPEECH)
    assert talk.after(LimitReached()) == [ConversationOver(Outcome.LIMIT_REACHED)]


@pytest.mark.parametrize(
    ("languages", "heard", "spoken"),
    [
        (("vi", "en"), "en", "en"),
        # Case does not count, and what a tag adds to its language does not either.
        (("vi", "en-US"), "EN-us", "en-US"),
        (("vi", "en-US"), "en-GB", "en-US"),
        (("vi", "en-US", "en-GB"), "en-GB", "en-GB"),
        (("vi", "zh-Hans"), "zh", "zh-Hans"),
        # None of the device's: the last one stays.
        (("vi", "en"), "fr", "vi"),
        # A tag that only starts with the same letters.
        (("en", "fil"), "fi", "en"),
    ],
)
def test_an_answer_s_language_is_the_device_s_that_the_person_spoke(
    languages, heard, spoken
) -> None:
    """response.start's language: one of the device's languages, whose fonts and voices it
    has; the first until one is heard."""
    talk = Talk(*languages)
    first = talk.after(*SPEECH, Voice(PCM))[2]
    assert isinstance(first, AnswerStarted) and first.language == languages[0]
    talk.after(Finished(), *SPEECH, Heard("...", language=heard))
    # Words with no language say nothing of it.
    [_, started, _] = talk.after(Heard("..."), Voice(PCM))
    assert isinstance(started, AnswerStarted) and started.language == spoken


def test_words_with_no_turn_open_say_their_language_alone() -> None:
    talk = Talk()
    talk.after(*SPEECH, Voice(PCM))
    assert talk.after(Heard("what is the weather", final=True, language="en")) == []
    assert talk.after(Finished(), SpeechEnded(), Voice(PCM))[1] == AnswerStarted(
        number(3), None, "en"
    )

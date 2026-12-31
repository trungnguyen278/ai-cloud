# SPDX-License-Identifier: MIT
"""What the live test asks, in which order, and what it is reckoned to take."""

from dataclasses import replace
from decimal import Decimal

import pytest
from live_model import recorded, small

from ai_cloud.conversation.settings import ConversationSettings
from tools.live_test import settings
from tools.live_test.clips import Clip
from tools.live_test.settings import LiveTestSettings
from tools.live_test.steps import Run, runs, steps

SHIPPED, CONVERSATION = settings.load()
# Of three seconds each, as people speak.
CLIPS = {name: Clip(name, bytes(96_000), 0.3, 2.7) for name in SHIPPED.clips}


def asked(
    wanted: LiveTestSettings = SHIPPED,
    conversation: ConversationSettings = CONVERSATION,
    clips: dict[str, Clip] = CLIPS,
) -> dict[str, Run]:
    return {run.name: run for run in runs(wanted, conversation, clips)}


def test_every_question_is_asked_before_any_is_asked_again() -> None:
    names = [(run.step, run.variant, run.round) for run in asked().values()]
    repeated = [name for name in names if name[0] not in ("quota", "hour")]
    assert [number for *_, number in repeated] == sorted(number for *_, number in repeated)
    assert len(repeated) == SHIPPED.repeats * len({name[:2] for name in repeated})
    # What ends in a refusal comes after what a refusal would spoil, and what takes an hour last.
    assert [name[0] for name in names[-2:]] == ["quota", "hour"]
    # Every clip is played, and every variant is held.
    assert {act.clip for step in steps(SHIPPED).values() for act in step.acts} == {
        *SHIPPED.clips,
        None,
    }
    assert {variant for _, variant, _ in names} == set(SHIPPED.variants)


def test_a_variant_changes_the_engine_and_nothing_else() -> None:
    shipped = CONVERSATION.gemini
    for run in asked().values():
        variant = SHIPPED.variants[run.variant]
        assert (run.gemini.detection, run.gemini.silence) == (variant.detection, variant.silence)
        same = {"detection", "silence", "count_timeout", "instructions", "context_trigger"}
        assert run.gemini.model_dump(exclude=same) == shipped.model_dump(exclude=same)
        if run.step != "quota":
            assert run.gemini.instructions == shipped.instructions
            assert run.gemini.context_trigger == shipped.context_trigger
        else:
            # What fills its instructions leaves the room that a conversation has.
            filled = SHIPPED.quota.tokens
            assert run.gemini.context_trigger == shipped.context_trigger + filled


def test_what_was_asked_otherwise_is_no_answer() -> None:
    before = asked()
    assert asked() == before

    def changed(after: dict[str, Run]) -> set[str]:
        return {
            name.rsplit("-", 1)[0] for name in after if after[name].digest != before[name].digest
        }

    again = {**CLIPS, "goodbye": replace(CLIPS["goodbye"], pcm=bytes(95_000))}
    assert changed(asked(clips=again)) == {f"talk-{variant}" for variant in SHIPPED.variants}
    silence = CONVERSATION.gemini.model_copy(update={"voice": "another"})
    other = CONVERSATION.model_copy(update={"gemini": silence})
    assert changed(asked(conversation=other)) == {name.rsplit("-", 1)[0] for name in before}
    # The same clips and settings, but told what was said.
    assert before["told-automatic-1"].digest != before["resumed-automatic-1"].digest


def test_the_whole_fits_what_it_may_take() -> None:
    every = asked().values()
    assert 0 < sum(run.cost for run in every) < Decimal(str(SHIPPED.most)) * 2 / 3
    limit = SHIPPED.tokens_per_minute
    for run in every:
        # Only the quota's step is to pass what a minute takes, and well before its last question.
        assert (run.tokens > limit * 1.5) is (run.step == "quota"), run.name
        assert run.tokens < limit or run.step == "quota", run.name


def test_a_conversation_is_reckoned_by_what_the_session_holds_at_each_turn() -> None:
    wanted, conversation = small()
    clips = {name: replace(clip, pcm=bytes(96_000)) for name, clip in recorded(wanted).items()}
    wanted = wanted.model_copy(update={"rest": 1, "answer": 6})
    gemini = conversation.gemini.model_copy(
        update={"instructions": "x" * 400, "context_trigger": 600}
    )
    conversation = conversation.model_copy(update={"gemini": gemini})
    found = asked(wanted, conversation, clips)
    run = found["others-automatic-1"]
    # Three turns, each of 100 tokens of instructions, and of 10 seconds of sound at 25 tokens
    # more than the one before, of which the session holds 600.
    assert run.tokens == 3 * 100 + 250 + 500 + 600
    assert run.seconds == 3 * (3 + 1 + 6 / 2)
    prices, hears = (conversation.prices[name] for name in (gemini.model, gemini.transcriber))
    million = 300 * prices.input_text + 1350 * prices.input_audio + 3 * 150 * prices.output_audio
    assert float(run.cost) == pytest.approx(million / 1e6)
    # A transcriber hears the same thirty seconds.
    manual = float(found["others-manual-1"].cost) - float(run.cost)
    assert manual == pytest.approx(30 * 25 * hears.input_audio / 1e6)

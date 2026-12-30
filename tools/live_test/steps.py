# SPDX-License-Identifier: MIT
"""What the live test asks, as conversations: which clips each one plays, and what it does in the
middle of them; and what each takes at most, before it is held."""

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from ai_cloud.conversation.domain.budget import Kind
from ai_cloud.conversation.service.metering import budget_of
from ai_cloud.conversation.settings import ConversationSettings, GeminiSettings
from tools.live_test.clips import Clip
from tools.live_test.settings import LiveTestSettings

# What Google counts: characters of English in a token, about (its guide Tokens, read
# 2026-12-31), and tokens in a second of sound in the Live API (its guide Best practices, read
# 2026-12-30).
_CHARACTERS = 4
_A_SECOND = 25
_FILLING = "This line only takes room, and asks nothing of you. "


@dataclass(frozen=True)
class Act:
    """One clip played, or only silence without one."""

    clip: str | None
    # What it waits for: the end of the turn; or, for the next act to come upon it, the seconds
    # of an answer that are heard (into), the clip's middle, or the model judging what it wrote
    # down; or Google saying that it closes the session.
    until: Literal["end", "answer", "middle", "judging", "leaving"] = "end"
    # What it does then: break the connection off, stop the model as the agent does, or nothing.
    then: Literal["lose", "stop"] | None = None


@dataclass(frozen=True)
class Step:
    """A conversation, which ends right after its last act, whatever is under way."""

    acts: tuple[Act, ...]
    variants: tuple[str, ...]
    repeats: bool = True
    # Whether the engine has the handles by which Google resumes a session. Without them it tells
    # the next one what was said.
    handles: bool = True


def steps(settings: LiveTestSettings) -> dict[str, Step]:
    lost = (
        # So that a handle can have come before the first loss.
        Act("question"),
        Act("question", "judging", "lose"),
        Act("pause", "middle", "lose"),
        Act("question", "middle"),
    )
    return {
        "talk": Step(
            tuple(map(Act, ("question", "english", "mixed", "pause", "goodbye"))),
            ("automatic", "automatic-500", "manual"),
        ),
        "others": Step(
            tuple(map(Act, ("aside", "television", "question"))), ("automatic", "manual")
        ),
        "over": Step(
            (
                Act("long", "answer"),
                Act("barge"),
                Act("long", "answer", "stop"),
                Act("question"),
                Act("long", "answer"),
            ),
            ("automatic", "manual"),
        ),
        "resumed": Step(lost, ("automatic",)),
        "told": Step(lost, ("automatic",), handles=False),
        "quota": Step((Act("question"),) * settings.quota.questions, ("automatic",), repeats=False),
        "hour": Step((Act(None, "leaving"), Act("question")), ("automatic",), repeats=False),
    }


@dataclass(frozen=True)
class Run:
    """One conversation to hold."""

    step: str
    variant: str
    round: int
    acts: tuple[Act, ...]
    handles: bool
    gemini: GeminiSettings
    # What it asked, and by which recordings: an answer to anything else is not one to it.
    digest: str
    # What it is reckoned to take: seconds, tokens of input in all, and US dollars.
    seconds: float
    tokens: int
    cost: Decimal

    @property
    def name(self) -> str:
        return f"{self.step}-{self.variant}-{self.round}"


def runs(
    settings: LiveTestSettings, conversation: ConversationSettings, clips: Mapping[str, Clip]
) -> list[Run]:
    """All of them, in their order: each question is asked once before any is asked again."""
    found = steps(settings)
    order = [
        (step, variant, number)
        for number in range(1, settings.repeats + 1)
        for step in found
        if found[step].repeats
        for variant in found[step].variants
    ]
    once = [
        (step, variant, 1)
        for step in found
        if not found[step].repeats
        for variant in found[step].variants
    ]
    return [
        _run(settings, conversation, clips, name, found[name], variant, number)
        for name, variant, number in order + once
    ]


def _run(
    settings: LiveTestSettings,
    conversation: ConversationSettings,
    clips: Mapping[str, Clip],
    name: str,
    step: Step,
    variant: str,
    number: int,
) -> Run:
    changed = settings.variants[variant]
    instructions, trigger = conversation.gemini.instructions, conversation.gemini.context_trigger
    if name == "quota":
        # No turn is to be charged less for a session that forgot what it held.
        trigger += settings.quota.tokens
        missing = settings.quota.tokens * _CHARACTERS - len(instructions)
        instructions += _FILLING * max(0, missing // len(_FILLING))
    gemini = conversation.gemini.model_copy(
        update={
            "detection": changed.detection,
            "silence": changed.silence,
            "count_timeout": settings.count_timeout,
            "instructions": instructions,
            "context_trigger": trigger,
        }
    )
    asked = [gemini.model_dump_json(), repr(step.acts), str(step.handles), *settings.languages]
    asked += [clips[act.clip].digest for act in step.acts if act.clip is not None]
    # The model is given all that the session holds again at each turn, so far as its context goes.
    prices = budget_of(conversation).prices
    model, transcriber = prices[gemini.model], prices[gemini.transcriber]
    text, held, seconds, tokens, cost = len(instructions) // _CHARACTERS, 0.0, 0.0, 0, Decimal(0)
    for act in step.acts:
        answer = settings.long_answer if act.clip == "long" else settings.answer
        given = settings.hour if act.clip is None else clips[act.clip].seconds + settings.rest
        seconds += given + (settings.into if act.until == "answer" else answer / 2)
        held += (given + answer) * _A_SECOND
        sound = round(min(held, gemini.context_trigger))
        tokens += text + sound
        cost += model.cost(Kind.INPUT_TEXT, text) + model.cost(Kind.INPUT_AUDIO, sound)
        cost += model.cost(Kind.OUTPUT_AUDIO, round(answer * _A_SECOND))
        if gemini.detection == "manual":
            cost += transcriber.cost(Kind.INPUT_AUDIO, round((given + answer) * _A_SECOND))
    digest = hashlib.sha256("\n".join(asked).encode()).hexdigest()[:16]
    return Run(
        name, variant, number, step.acts, step.handles, gemini, digest, seconds, tokens, cost
    )

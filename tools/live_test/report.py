# SPDX-License-Identifier: MIT
"""The live test's report: what its logs say of each question that ADR-0033 and ADR-0034 leave to
it, in their order, then of the rest of ADR-0017's decision 9. It holds figures alone, and no word
that anyone said."""

import math
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal

from ai_cloud.conversation.adapters.gemini import VOICE_RATE
from ai_cloud.conversation.domain.budget import Budget, Kind
from tools.live_test.settings import LiveTestSettings
from tools.live_test.talk import MINUTE, read

type Entry = Mapping[str, Any]

NOTHING = "The logs have nothing of it."
# Of a model that never says that an answer is whole.
_NEVER_WHOLE = (
    "no generationComplete came in any conversation, so that nothing tells an answer that was "
    "stopped from one that came to its own end"
)
USAGE_PAGE = "https://aistudio.google.com/usage"
RATE_PAGE = "https://aistudio.google.com/rate-limit"
# Of 16 bits a sample.
_VOICE_SECOND = VOICE_RATE * 2


@dataclass
class Turn:
    """What came of one clip, until the next."""

    clip: str
    began: float
    # Its speech, and the longest quiet in it.
    begins: float
    ends: float
    gap: tuple[float, float]
    # The model that converses, and the one that writes the person's words down: the same one, but
    # in the manual mode.
    model: str
    writer: str
    # Seconds before the end of the speech from which on it is not cut short.
    near: float
    # What came since it began, and whether an answer was under way as it did.
    entries: list[Entry] = field(default_factory=list)
    over_answer: bool = False

    @property
    def manual(self) -> bool:
        return self.writer != self.model

    @property
    def messages(self) -> list[Entry]:
        return _of(self.model, self.entries)

    @property
    def written(self) -> list[Entry]:
        """The messages that have the person's words."""
        return _of(self.writer, self.entries)

    def first(self, *names: str, after: float = 0.0) -> Entry | None:
        """The first message with one of ``names``, from ``after`` on."""
        found = (each for each in self.messages if each["at"] >= after)
        return next((each for each in found if any(map(each.get, names))), None)

    def reached(self) -> bool | None:
        """Whether what was to be done in its middle was; None when nothing was to be."""
        return next((each["reached"] for each in self.entries if each["event"] == "reached"), None)

    @property
    def goes_on(self) -> bool:
        """Whether its answer was still under way as the next one began."""
        reached = {e["what"]: e["reached"] for e in self.entries if e["event"] == "reached"}
        # One that was asked to stop is over once nothing more came of it.
        return reached.get("answer", False) and not reached.get("quiet", False)

    def did(self, what: str) -> float | None:
        """When that was done, in this turn."""
        done = (each for each in self.entries if each["event"] == "did" and each["what"] == what)
        return next((each["at"] for each in done), None)

    @property
    def lost(self) -> bool:
        """Whether a session was lost in it, before it was the conversation's end that closed it."""
        close = self.did("close") or math.inf
        return any(each["event"] == "lost" and each["at"] < close for each in self.entries)

    @property
    def since(self) -> float | None:
        """From when on what comes is of its own answer: one that it cut into is to end first."""
        if not self.over_answer:
            return self.began
        if (cut := self.first("interrupted", "ended", after=self.began)) is None:
            return None
        # An interrupted turn has its end yet to come, with the last of its words.
        end, own = (self.first(*of, after=cut["at"]) for of in (["ended"], ["voice", "calls"]))
        ends = end if end and own and end["at"] <= own["at"] else cut
        # A hair later: the last words that it cut into can come in the same millisecond.
        return math.nextafter(ends["at"], math.inf)

    @property
    def answer(self) -> float | None:
        """When the first sound of an answer to it came, or a call to a tool."""
        if self.since is None:
            return None
        found = self.first("voice", "calls", after=self.since)
        return None if found is None else found["at"]

    def ending(self, sent: float) -> Literal["whole before", "went on", "stopped", "unseen"]:
        """How its answer ended, of which the model was told at ``sent`` to stop. One that came to
        its own end has a generationComplete, which one that is interrupted has not (google-genai
        3.12.0, types.LiveServerContent)."""
        whole, end = self.first("generated"), self.first("ended", after=sent)
        if whole is not None and whole["at"] < sent:
            return "whole before"
        if whole is not None and (end is None or whole["at"] <= end["at"]):
            return "went on"
        return "unseen" if end is None else "stopped"

    @property
    def starts(self) -> list[float]:
        """When the detector heard a speech begin; the transcriber, too, at each word of it."""
        if self.manual:
            return [e["at"] for e in self.written if e.get("interim")]
        return [e["at"] for e in self.messages if e.get("activity") == "ACTIVITY_START"]

    @property
    def stops(self) -> list[float]:
        """When it said that one ended."""
        if self.manual:
            return [e["at"] for e in self.written if e.get("heard")]
        return [e["at"] for e in self.messages if e.get("activity") == "ACTIVITY_END"]

    @property
    def cut(self) -> bool:
        """Whether the speech was taken to be over before it was. A pause that was asked for is
        no end of it, but for an answer that comes in it."""
        if self.answer is not None and self.answer < self.ends - self.near:
            return True
        pause = self.clip == "pause"
        return not pause and any(stop < self.ends - self.near for stop in self.stops)

    def text(self, name: str, after: float = 0.0) -> str:
        messages = self.written if name == "heard" else self.messages
        return "".join(e.get(name) or "" for e in messages if e["at"] >= after)


@dataclass
class Held:
    """One conversation that was held to its end."""

    begin: Entry
    entries: list[Entry]
    turns: list[Turn]

    @property
    def step(self) -> str:
        return str(self.begin["step"])

    @property
    def variant(self) -> str:
        return str(self.begin["variant"])

    @property
    def messages(self) -> list[Entry]:
        """Those of the model that converses."""
        return _of(self.begin["model"], self.entries)


def is_answered(entries: Sequence[Entry], digest: str | None = None) -> bool:
    """Whether a conversation was held to its end; by ``digest``, that very one. For the quota's,
    a close for the quota is that end, once a turn was counted."""
    begin, end = entries[0], entries[-1]
    if end["event"] != "end" or digest not in (None, begin["digest"]):
        return False
    if (begin["step"], end["outcome"]) == ("quota", "limit"):
        return any(each["event"] == "used" for each in entries)
    return bool(end["outcome"] == "done")


def _of(model: str, entries: Sequence[Entry]) -> list[Entry]:
    """The messages of ``model``."""
    return [each for each in entries if each["event"] == "message" and each["model"] == model]


def _held(entries: list[Entry], near: float) -> Held:
    begin = entries[0]
    model = begin["model"]
    turns: list[Turn] = []
    for each in entries:
        if each["event"] == "clip":
            before = turns[-1] if turns else None
            at = each["at"]
            turns.append(
                Turn(
                    each["clip"],
                    at,
                    at + each["begins"],
                    at + each["ends"],
                    (at + each["gap"][0], at + each["gap"][1]),
                    model,
                    begin["transcriber"] if begin["detection"] == "manual" else model,
                    near,
                    over_answer=before is not None and before.goes_on,
                )
            )
        elif turns:
            turns[-1].entries.append(each)
    return Held(begin, entries, turns)


def write(
    logs: Iterable[Path], digests: Mapping[str, str], settings: LiveTestSettings, budget: Budget
) -> str:
    """The report on ``logs``, of the conversations that ``digests`` has by their names: the
    settings or the recordings of any other have changed since. All of them were paid for."""
    every: list[list[Entry]] = []
    held: list[Held] = []
    missing = dict.fromkeys(digests)
    for path in sorted(logs):
        found = read(path)
        every += found
        answered = [each for each in found if is_answered(each, digests.get(path.stem, ""))]
        if answered:
            # The last that was, though it was asked again and that broke off.
            held.append(_held(answered[-1], settings.near))
            del missing[path.stem]
    return "\n".join(_Report(held, every, list(missing), settings, budget).lines()) + "\n"


class _Report:
    def __init__(
        self,
        held: list[Held],
        every: list[list[Entry]],
        missing: list[str],
        settings: LiveTestSettings,
        budget: Budget,
    ) -> None:
        self._held = held
        self._every = every
        self._missing = missing
        self._settings = settings
        self._budget = budget
        self._variants = [
            name for name in settings.variants if any(each.variant == name for each in held)
        ]

    def lines(self) -> list[str]:
        models = sorted({each.begin["model"] for each in self._held})
        lines = [
            "# The live test",
            "",
            f"{len(self._held)} of {len(self._held) + len(self._missing)} conversations held, with "
            f"{', '.join(models) or 'no model yet'}. Seconds, unless said otherwise. A figure "
            "such as 3 of 4 counts clips; p50, p95 and p99 are percentiles by the nearest rank, "
            "so p99 of fewer than 100 is the longest.",
        ]
        if self._missing:
            lines += ["", f"Not held to their end: {', '.join(self._missing)}."]
        for title, ask in self._sections():
            lines += ["", f"## {title}", ""]
            found = ask()
            lines += [f"- {each}" for each in found] or [NOTHING]
        return lines

    def _sections(self) -> list[tuple[str, Callable[[], list[str]]]]:
        return [
            ("To read at Google's, and to send along with this report", self._at_google),
            ("ADR-0033, 1: whether voiceActivity comes unasked", self._activity),
            ("ADR-0033, 2: waitingForInput, its turnComplete and the next speech", self._waits),
            ("ADR-0033, 3: whether an empty client content stops the model", self._stop),
            ("ADR-0033, 4: answer_wait, silence and lead", self._delays),
            ("ADR-0033, 5: the order of the transcripts", self._transcripts),
            ("ADR-0033, 6: what a session after a lost one knows", self._lost),
            ("ADR-0033, 7: how Google closes for the quota", self._closes),
            ("ADR-0033, 8: which mode serves", self._serves),
            ("ADR-0034, 1: whether the transcriber tells what it takes", self._transcriber),
            ("ADR-0034, 2: the first count of a resumed session", self._resumed),
            ("ADR-0034, 3: an answer in several turns", self._several),
            ("ADR-0034, 4: whether a day's counts are AI Studio's", self._days),
            ("ADR-0034, 5: whether a minute counts the session again at each turn", self._minute),
            ("ADR-0034, 6: whether a turn that is cut is charged", self._charged),
            ("ADR-0034, 7: whether a turn that is stopped ends with its count", self._counted),
            ("ADR-0034, 8: whether a count comes after its turnComplete", self._late),
            ("ADR-0017, 9: the languages", self._languages),
            ("ADR-0017, 9: what is not for the device", self._silences),
            ("ADR-0017, 9: the goodbye", self._goodbyes),
            ("ADR-0017, 9: GoAway", self._leaves),
        ]

    # What the questions share.

    def _every_turn(self, variant: str, *clips: str) -> list[Turn]:
        return [
            turn
            for each in self._held
            if each.variant == variant and each.step != "quota"
            for turn in each.turns
            if turn.clip in clips
        ]

    def _turns(self, variant: str, *clips: str) -> list[Turn]:
        """Those that kept their session: what one says in which it was lost is not the model's."""
        return [turn for turn in self._every_turn(variant, *clips) if not turn.lost]

    @property
    def _spoken(self) -> list[str]:
        """The clips that ask something of the device."""
        return [name for name, clip in self._settings.clips.items() if clip.expects]

    def _whole(self, variant: str) -> list[Turn]:
        """The turns on those that nothing was done in the middle of."""
        found = self._turns(variant, *self._spoken, "long")
        return [turn for turn in found if turn.clip == "long" or turn.reached() is None]

    def _right(self, turn: Turn, after: float | None) -> bool:
        """Whether what was said from ``after`` on has a word of a right answer."""
        words = "" if after is None else _plain(turn.text("said", after))
        return any(_plain(each) in words for each in self._settings.clips[turn.clip].expects)

    def _at_google(self) -> list[str]:
        days = sorted({day for day, _, _ in self._used()})
        if not days:
            return []
        return [
            f"**usage:** the tokens that {USAGE_PAGE} has of {' and '.join(days)}, for each model "
            "and for the project of the key, a day or more later: its graphs come late",
            f"**rate limit:** the tokens a minute that {RATE_PAGE} has of the model, their peak "
            "and their limit",
        ]

    # ADR-0033's questions.

    def _activity(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = self._whole(variant)
            if not turns or turns[0].manual:
                continue
            started = [t for t in turns if t.starts and t.starts[0] <= (t.answer or math.inf)]
            ended = [t for t in turns if t.stops and t.stops[-1] <= (t.answer or math.inf)]
            begins = [turn.starts[0] - turn.begins for turn in started if turn.starts]
            ends = [turn.stops[-1] - turn.ends for turn in ended]
            lines.append(
                f"{variant}: ACTIVITY_START came before the answer in {len(started)} of "
                f"{len(turns)}, {_spread(begins)} after the speech began; ACTIVITY_END in "
                f"{len(ended)} of {len(turns)}, {_spread(ends)} after it ended"
            )
        return lines

    def _waits(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = [turn for turn in self._turns(variant, "pause") if turn.reached() is None]
            if not turns:
                continue
            waited, together, apart, nexts, delays, orders = 0, 0, [], [], [], Counter()
            alone = 0
            for turn in turns:
                wait = turn.first("waits")
                needs = next((m for m in turn.messages if _waits(m)), None)
                orders[_order(turn)] += 1
                if needs is None:
                    continue
                waited += 1
                delays.append(needs["at"] - turn.gap[0])
                if needs.get("ended"):
                    together += 1
                elif wait is not None:
                    alone += 1
                    # The end that comes after the next speech, or a voice, is of those.
                    voices = [m["at"] for m in turn.messages if m.get("voice")]
                    over = min((at for at in turn.starts + voices if at > wait["at"]), default=None)
                    ends = [m["at"] for m in turn.messages if m.get("ended")]
                    ends = [at for at in ends if over is None or at < over]
                    if ends:
                        apart.append(min((at - wait["at"] for at in ends), key=abs))
                nexts += [at - needs["at"] for at in turn.starts if at > needs["at"]][:1]
            lines += [
                f"{variant}: a wait came in {waited} of {len(turns)}, in one message with its "
                f"turnComplete in {together}; {_spread(delays)} after the speech paused",
                f"{variant}: a waitingForInput with a turnComplete of its own, before anything "
                f"else was said: {len(apart)} of {alone}, from the one to the other "
                f"{_spread(apart)} (below nought, the turnComplete came first, and verdict_wait "
                "is to be more)",
                f"{variant}: from the wait to the next speech's start: {_spread(nexts)}",
                *(
                    f"{variant}: {count} of {len(turns)} in the order: {order}"
                    for order, count in orders.most_common()
                ),
            ]
        return lines

    @property
    def _tells_whole(self) -> bool:
        """Whether Google says when an answer is whole: what tells one that was stopped from one
        that came to its own end."""
        return any("generated" in m for held in self._held for m in held.messages)

    def _stop(self) -> list[str]:
        lines = []
        for variant in self._variants:
            stops = [
                (turn, at, after)
                for held in self._held
                if held.variant == variant
                for turn, after in zip(held.turns, [*held.turns[1:], None], strict=False)
                if (at := turn.did("stop")) is not None
            ]
            if not stops:
                continue
            # How each ended that the engine told Google to stop, and what came of it after.
            asked: defaultdict[str, list[list[Entry]]] = defaultdict(list)
            ends, interrupts = [], 0
            for turn, at, _ in stops:
                if (sent := _sent(turn.entries, at)) is None:
                    continue
                later = [m for m in turn.messages if m["at"] >= sent]
                how = turn.ending(sent) if self._tells_whole else "unseen"
                asked[how].append(later)
                if how == "stopped":
                    ends.append(next(m["at"] for m in later if m.get("ended")) - sent)
                    interrupts += any(m.get("interrupted") for m in later)

            def voices(*hows: str, asked: Mapping[str, list[list[Entry]]] = asked) -> str:
                found = [later for how in hows for later in asked.get(how, [])]
                return _spread([_voice(later) for later in found])

            next_ = [after for _, _, after in stops if after is not None]
            lines += [
                f"{variant}: asked to stop {sum(map(len, asked.values()))} of {len(stops)} "
                f"answers. The turn ended, with the answer not whole, in {len(asked['stopped'])}, "
                f"after {_spread(ends)}, with an interrupted in {interrupts}; the answer went on "
                f"until it was whole in {len(asked['went on'])}; it was whole before it was asked "
                f"to stop in {len(asked['whole before'])}; no end was seen in "
                f"{len(asked['unseen'])}",
                f"{variant}: voice that still came, in seconds of it: where the turn ended, "
                f"{voices('stopped')}; where it went on, or no end was seen, "
                f"{voices('went on', 'unseen')}",
                f"{variant}: the next question was answered in "
                f"{sum(1 for turn in next_ if turn.answer)} of {len(next_)}",
            ]
        if lines and not self._tells_whole:
            lines.append(_NEVER_WHOLE)
        if lines:
            lines.append(
                "whether a stop leaves nothing in the history (ADR-0017, 9) is not asked here"
            )
        return lines

    def _delays(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = self._whole(variant)
            every = self._every_turn(variant, *self._spoken, "long")
            lost = [turn for turn in every if turn.lost and turn.did("lose") is None]
            if lost:
                lines.append(
                    f"{variant}: a session was lost, unasked, in {len(lost)} of {len(every)}, "
                    "which are in no other figure of this variant"
                )
            if not turns:
                continue
            answered = [turn for turn in turns if turn.answer is not None and not turn.cut]
            silent = [turn for turn in turns if turn.answer is None]
            ends = [
                turn.answer - turn.stops[-1]
                for turn in answered
                if turn.answer is not None and turn.stops and turn.stops[-1] <= turn.answer
            ]
            speech = [turn.answer - turn.ends for turn in answered if turn.answer is not None]
            name = "the transcript" if turns[0].manual else "ACTIVITY_END"
            lines += [
                f"{variant}: first output after {name}, from which answer_wait runs: "
                f"{_spread(ends)}; after the speech itself: {_spread(speech)}",
                f"{variant}: no answer at all to {len(silent)} of {len(turns)}",
                f"{variant}: cut short {sum(1 for turn in turns if turn.cut)} of {len(turns)}",
            ]
            waits = [
                message["at"] - max(stop for stop in turn.stops if stop <= message["at"])
                for turn in turns
                for message in turn.messages
                if _waits(message) and any(stop <= message["at"] for stop in turn.stops)
            ]
            lines.append(f"{variant}: waitingForInput after {name}: {_spread(waits)}")
            if turns[0].manual:
                leads = [turn.starts[0] - turn.begins for turn in turns if turn.starts]
                lines.append(
                    f"{variant}: the transcriber's first words after the speech began, which lead "
                    f"is to be more than: {_spread(leads)}"
                )
        return lines

    def _transcripts(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = [turn for turn in self._whole(variant) if turn.answer is not None]
            if not turns:
                continue
            heard, late, answered = [], [], 0
            for turn in turns:
                assert turn.answer is not None
                words = [m["at"] for m in turn.written if m.get("heard")]
                heard += [words[-1] - turn.answer] if words else []
                ends = [m["at"] for m in turn.messages if m.get("ended")]
                ends = [at for at in ends if at > turn.answer]
                if ends:
                    answered += 1
                    said = [m["at"] for m in turn.messages if m.get("said")]
                    late += [at - ends[-1] for at in said[-1:] if at > ends[-1]]
            lines += [
                f"{variant}: the last of the person's words, from the first sound of the answer: "
                f"{_spread(heard)}",
                f"{variant}: an answer's last words came after its turnComplete in {len(late)} of "
                f"{answered}, by {_spread(late)}",
            ]
        return lines

    def _lost(self) -> list[str]:
        """By how the session was opened that answered, whatever its step was to have it be."""
        lines = []
        found: defaultdict[tuple[str, str], list[tuple[Turn, float]]] = defaultdict(list)
        resumed = "resumed by its handle"
        for step in ("resumed", "told"):
            turns = [turn for held in self._held if held.step == step for turn in held.turns]
            waited = [
                each["reached"]
                for turn in turns
                for each in turn.entries
                if each["event"] == "reached" and each["what"] == "judging"
            ]
            if waited:
                lines.append(
                    f"{step}: the moment to lose the session, a question written down and not yet "
                    f"answered, never came in {waited.count(False)} of {len(waited)}"
                )
            for turn in turns:
                if (at := turn.did("lose")) is None:
                    continue
                name, what = _after(turn, at), "the last question, asked by its words"
                if turn.clip == "pause":
                    what = "a sentence cut in two"
                    if name == resumed:
                        # The engine asks again by its words what the lost session was judging, and
                        # an answer then says nothing of what the handle keeps.
                        what += (
                            ", its first half asked again by its words"
                            if _asked_again(turn, at)
                            else ", known by the handle alone"
                        )
                found[name, what].append((turn, at))
        for (name, what), lost in sorted(found.items()):
            answers = [
                first["at"] - max(at, turn.ends)
                for turn, at in lost
                if (first := turn.first("voice", after=at)) is not None
            ]
            right = sum(1 for turn, at in lost if self._right(turn, at))
            lines.append(
                f"{name}, {what}: answered {len(answers)} of {len(lost)}, after "
                f"{_spread(answers)}, with a word that a right answer has in {right}"
            )
        return lines

    def _closes(self) -> list[str]:
        """Every close and refusal, of those that broke a conversation off too, but for the closes
        that this asked for."""
        found: Counter[str] = Counter()
        for entries in self._every:
            ours = False
            for each in entries:
                ours = ours or (each["event"], each.get("what")) == ("did", "lose")
                if each["event"] not in ("lost", "refused"):
                    continue
                if ours and each["event"] == "lost":
                    ours = False
                    continue
                words = str(each["words"]).casefold()
                signs = [sign for sign in ("exhausted", "quota") if sign in words]
                has = f", its reason with {' and '.join(signs)}" if signs else ""
                found[f"{each['event']} with {each['code']}{has}"] += 1
        if not found:
            count = len(self._every)
            return [f"Google closed and refused nothing, in {count} conversations"] if count else []
        limited = sum(1 for entries in self._every if entries[-1].get("outcome") == "limit")
        return [
            *(f"{what}: {count}" for what, count in found.most_common()),
            f"the engine ended {limited} conversations limit_reached",
            "what Google said each time is in the logs, `words`, which this does not repeat",
        ]

    def _serves(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = self._whole(variant)
            if not turns:
                continue
            found = sum(
                1
                for turn in turns
                if turn.starts and turn.stops and turn.starts[0] <= (turn.answer or math.inf)
            )
            answered = sum(1 for turn in turns if turn.answer is not None)
            right = [turn for turn in turns if self._settings.clips[turn.clip].expects]
            lines.append(
                f"{variant}: {found} of {len(turns)} speeches found before their answer, "
                f"{sum(1 for turn in turns if turn.cut)} cut short, {answered} answered, "
                f"{sum(1 for turn in right if self._right(turn, turn.since))} of {len(right)} "
                "with a word that a right answer has"
            )
        if lines:
            lines.append(
                "automatic serves unless it finds no speech before its answer, or cuts speech "
                "short (ADR-0017, decision 2)"
            )
        return lines

    # ADR-0034's.

    def _transcriber(self) -> list[str]:
        held = [each for each in self._held if each.begin["detection"] == "manual"]
        if not held:
            return []
        told, tokens, seconds, conversations = 0, 0, 0.0, 0
        for each in held:
            usage = [m for m in _of(each.begin["transcriber"], each.entries) if "usage" in m]
            told += len(usage)
            conversations += bool(usage)
            tokens += sum(m["usage"].get("prompt_token_count", 0) for m in usage)
            seconds += each.entries[-1]["at"]
        return [
            f"its sessions told what they took in {conversations} of {len(held)} conversations, "
            f"in {told} messages, whose tokens of input add up to {tokens}, in {seconds:.0f} "
            "seconds of conversations"
        ]

    def _resumed(self) -> list[str]:
        lines = []
        for each in self._held:
            counts = [
                (m["session"], m["usage"].get("prompt_token_count", 0), m["usage"])
                for m in each.messages
                if "usage" in m
            ]
            resumes = {
                opened["session"]
                for opening, opened in _openings(each.entries)
                if opening["resumes"]
            }
            for before, after in pairwise(counts):
                if after[0] != before[0] and after[0] in resumes:
                    lines.append(
                        f"{each.step}: {after[1]} tokens of input, where the session before had "
                        f"{before[1]} in its last count, and gave "
                        f"{before[2].get('response_token_count', 0)}"
                    )
        return lines

    def _several(self) -> list[str]:
        if not self._held:
            return []
        ends = [
            message
            for each in self._held
            for message in each.messages
            if message.get("ended") and message.get("status") == "IN_PROGRESS"
        ]
        counted = [end["usage"].get("prompt_token_count", 0) for end in ends if "usage" in end]
        if not ends:
            return ["no turn was seen to end with IN_PROGRESS: this stays open"]
        return [
            f"{len(ends)} turns ended with IN_PROGRESS, {len(counted)} with a count of their own, "
            f"whose tokens of input are {', '.join(map(str, counted))}"
        ]

    def _used(self) -> dict[tuple[str, str, bool], Counter[str]]:
        """What was taken in each of Google's days, of each model, estimated and counted."""
        totals: defaultdict[tuple[str, str, bool], Counter[str]] = defaultdict(Counter)
        for entries in self._every:
            began = datetime.fromisoformat(entries[0]["date"])
            for each in entries:
                if each["event"] == "used":
                    day = self._budget.day(began + timedelta(seconds=each["at"]))
                    totals[day.isoformat(), each["model"], each["estimated"]].update(each["units"])
        return totals

    def _days(self) -> list[str]:
        lines = []
        for (day, model, estimated), units in sorted(self._used().items()):
            prices = self._budget.prices.get(model)
            cost = (
                sum((prices.cost(Kind(kind), count) for kind, count in units.items()), Decimal(0))
                if prices
                else Decimal(0)
            )
            counts = ", ".join(f"{count} {kind}" for kind, count in sorted(units.items()))
            lines.append(
                f"{day} in {self._budget.zone.key}, {model}, "
                f"{'estimated' if estimated else 'counted'}: {counts}; ${cost:.4f} at list prices"
            )
        if lines:
            lines.append("Google's own count is the **usage** above, to hold against these")
        return lines

    def _minute(self) -> list[str]:
        lines = []
        for each in self._held:
            if each.step != "quota":
                continue
            # The engine takes a token for each letter of the instructions where nothing was counted
            # before, some four times what they are. So a turn that was not counted is taken at what
            # the last counted one took, and is left out before any.
            counts: list[tuple[float, int]] = []
            for e in each.entries:
                if e["event"] != "used":
                    continue
                if not e["estimated"]:
                    given = sum(n for kind, n in e["units"].items() if kind.startswith("input"))
                    counts.append((e["at"], given))
                elif counts:
                    counts.append((e["at"], counts[-1][1]))
            most = max(
                (
                    sum(tokens for at, tokens in counts if last - MINUTE < at <= last)
                    for last, _ in counts
                ),
                default=0,
            )
            limit = self._settings.tokens_per_minute
            closed = each.entries[-1]["outcome"] == "limit"
            if not counts:
                lines.append(
                    f"Google closed {'it' if closed else 'nothing'} for its quota, and counted no "
                    "turn of it, which tells nothing of a minute"
                )
                continue
            if closed and most > limit:
                tells = "as it would where a minute counts the session again at each turn"
            elif closed:
                tells = f"though they are no more than {limit}: another limit, or another count"
            elif most > 2 * limit:
                tells = (
                    f"so a minute does not count the session again, or {limit} is not this key's "
                    "limit"
                )
            else:
                # Two of Google's minutes may share them, since it does not say when one begins.
                tells = f"which tells nothing: they are no more than twice {limit}"
            lines.append(
                f"{len(counts)} turns were counted or estimated, with {most} tokens of input in "
                f"their fullest {MINUTE:.0f} seconds, each turn's session again; Google closed "
                f"{'it' if closed else 'nothing'} for its quota, {tells}"
            )
        if lines:
            lines.append("Google's own count is the **rate limit** above, to hold against these")
        return lines

    def _charged(self) -> list[str]:
        estimates = [
            sum(each["units"].values())
            for entries in self._every
            for each in entries
            if each["event"] == "used" and each["estimated"]
        ]
        if not self._held:
            return []
        return [
            f"{len(estimates)} turns were never counted, and are estimated at {sum(estimates)} "
            "tokens in all",
            "the **usage** above tells: at the counted lines of ADR-0034, 4 alone, such a turn is "
            "not charged; at both together, it is",
        ]

    def _counted(self) -> list[str]:
        found: defaultdict[tuple[str, str], list[tuple[float | None, float | None]]]
        found, own = defaultdict(list), Counter[tuple[str, str]]()
        untold = False
        for each in self._held:
            for turn in each.turns:
                for what in ("stop", "close"):
                    if (at := turn.did(what)) is None:
                        continue
                    if (sent := _sent(turn.entries, at)) is None:
                        continue
                    called = any(m.get("calls") for m in turn.messages)
                    place = (
                        "after the goodbye's call"
                        if called
                        else "in a speech"
                        if turn.answer is None or turn.answer > at
                        else "in an answer"
                    )
                    if place == "in an answer" and not self._tells_whole:
                        untold = True
                        continue
                    # The turn of a call does not end by itself, though its answer is whole.
                    how = turn.ending(sent)
                    if how == "went on" or (how == "whole before" and not called):
                        own[each.variant, place] += 1
                        continue
                    end = turn.first("ended", after=sent)
                    # The count is the last that comes with the end, or the first after it. The
                    # engine waits for the end, so that a count without one is none.
                    uses = [m for m in turn.messages if "usage" in m and m["at"] >= sent]
                    late = [m for m in uses if end is not None and m["at"] >= end["at"]]
                    count = None if end is None else next(iter(late or uses[-1:]), None)
                    ended, counted = (None if m is None else m["at"] - sent for m in (end, count))
                    found[each.variant, place].append((ended, counted))
        lines = []
        for variant, place in sorted({*found, *own}):
            ends, counts = (
                [each[of] for each in found[variant, place] if each[of] is not None]
                for of in (0, 1)
            )
            lines.append(
                f"{variant}, {place}: told to stop, the turn ended in {len(ends)} of "
                f"{len(found[variant, place])}, after {_spread(ends)}; its count came in "
                f"{len(counts)}, after {_spread(counts)}, which count_timeout is to be more than"
            )
            if left := own[variant, place]:
                lines[-1] += f"; {left} more came to their own end, and tell nothing of it"
        return [*lines, _NEVER_WHOLE] if untold else lines

    def _late(self) -> list[str]:
        ends, bare, late = 0, 0, []
        for each in self._held:
            waiting: float | None = None
            for message in each.messages:
                if message.get("ended"):
                    ends += 1
                    waiting = None if "usage" in message else message["at"]
                    bare += waiting is not None
                elif "usage" in message and waiting is not None:
                    late.append(message["at"] - waiting)
                    waiting = None
        if not ends:
            return []
        return [
            f"{bare} of {ends} turnComplete came with no count; a count came in a later message "
            f"after {len(late)} of them, by {_spread(late)}"
        ]

    # The rest of ADR-0017's decision 9.

    def _languages(self) -> list[str]:
        lines = []
        for variant in self._variants:
            for clip in self._spoken:
                said = _words(self._settings.clips[clip].say)
                shares = [
                    _alike(said, _words(turn.text("heard")))
                    for turn in self._turns(variant, clip)
                    if turn.reached() is None
                ]
                if shares:
                    lines.append(
                        f"{variant}, {clip}: {sum(shares) / len(shares):.0%} of its words written "
                        f"down, {min(shares):.0%} at the least, of {len(shares)}"
                    )
        return lines

    def _silences(self) -> list[str]:
        lines = []
        for variant in self._variants:
            for clip in ("aside", "television"):
                turns = self._turns(variant, clip)
                if lost := len(self._every_turn(variant, clip)) - len(turns):
                    lines.append(f"{variant}, {clip}: the session was lost in {lost} more")
                if not turns:
                    continue
                silent = [turn for turn in turns if turn.answer is None]
                ends = [m for turn in silent for m in turn.messages if m.get("ended")]
                statuses = Counter(str(m.get("status")) for m in ends)
                told = sum(1 for turn in silent if turn.first("ended"))
                lines.append(
                    f"{variant}, {clip}: silent to {len(silent)} of {len(turns)}, with a "
                    f"turnComplete in {told}, of status "
                    f"{', '.join(f'{name} {n}' for name, n in statuses.most_common()) or 'none'}"
                )
        return lines

    def _goodbyes(self) -> list[str]:
        lines = []
        for variant in self._variants:
            turns = self._turns(variant, "goodbye")
            others = [t for t in self._whole(variant) if t.first("calls")]
            if turns:
                called = sum(1 for turn in turns if turn.first("calls"))
                spoke = sum(1 for turn in turns if turn.first("voice"))
                lines.append(
                    f"{variant}: the model called to end the conversation in {called} of "
                    f"{len(turns)}, and spoke in {spoke}; it called so after {len(others)} other "
                    "clips"
                )
        return lines

    def _leaves(self) -> list[str]:
        held = [each for each in self._held if each.step == "hour"]
        lines = []
        for each in held:
            model, end = each.begin["model"], each.entries[-1]["at"]
            opened = {
                e["session"]: e["at"]
                for e in each.entries
                if e["event"] == "opened" and e["model"] == model
            }
            goes = next((m for m in each.messages if "leaves_in" in m), None)
            if goes is None:
                lost = {e["session"]: e["at"] for e in each.entries if e["event"] == "lost"}
                lasted = [lost.get(number, end) - at for number, at in opened.items()]
                lines.append(
                    f"none came in {len(lasted)} sessions, of which the longest lasted "
                    f"{max(lasted, default=0):.0f} seconds"
                )
                continue
            into = goes["at"] - opened.get(goes["session"], 0)
            next_ = next((at - goes["at"] for at in opened.values() if at > goes["at"]), None)
            answered = any(turn.answer is not None for turn in each.turns)
            lines.append(
                f"it came {into:.0f} seconds into the session, {goes['leaves_in']} before "
                f"the close; the next session was open "
                f"{'never' if next_ is None else f'{next_:.2f} seconds'} after it, and the "
                f"question asked meanwhile was {'answered' if answered else 'not answered'}"
            )
        spoken = [_voice(turn.messages) for each in self._held for turn in each.turns]
        if held:
            lines.append(
                f"the most voice that came in one clip, of all conversations, was "
                f"{max(spoken, default=0):.0f} seconds; most long answers were cut into or stopped"
            )
        return lines


def _waits(message: Entry) -> bool:
    return bool(message.get("waits")) or message.get("reason") == "NEED_MORE_INPUT"


def _order(turn: Turn) -> str:
    """The signs of a clip with a pause, in the order in which they came."""
    signs = []
    for each in turn.messages:
        names = [
            *([each["activity"]] if "activity" in each else []),
            *(["voice"] if each.get("voice") else []),
            *(["waitingForInput"] if each.get("waits") else []),
            *(["interrupted"] if each.get("interrupted") else []),
            *([f"turnComplete {each.get('status', '')}".strip()] if each.get("ended") else []),
        ]
        if (sign := " with ".join(names)) and signs[-1:] != [sign]:
            signs.append(sign)
    return ", ".join(signs) or "nothing"


def _sent(entries: Sequence[Entry], after: float) -> float | None:
    """When the engine told the model to stop, from ``after`` on."""
    found = (e for e in entries if e["event"] == "sent" and e["what"] == "stop")
    return next((e["at"] for e in found if e["at"] >= after), None)


def _voice(messages: Sequence[Entry]) -> float:
    """The seconds of voice in ``messages``."""
    return float(sum(m.get("voice", 0) for m in messages) / _VOICE_SECOND)


def _after(turn: Turn, at: float) -> str:
    """What the session knew that followed the one that was lost at ``at``, in plain words: of
    several, the one that answered."""
    answer = turn.first("voice", "calls", after=at)
    until = math.inf if answer is None else answer["at"]
    opened = [
        opening
        for opening, opened in _openings(turn.entries)
        if opening["model"] == turn.model and at <= opened["at"] <= until
    ]
    if not opened:
        return "with no session after it"
    if opened[-1]["resumes"]:
        return "resumed by its handle"
    return "told what was said" if opened[-1]["told"] else "opened with nothing of what was said"


def _asked_again(turn: Turn, at: float) -> bool:
    """Whether the engine gave the model what was said by its words, from ``at`` to the answer."""
    answer = turn.first("voice", "calls", after=at)
    until = math.inf if answer is None else answer["at"]
    return any(
        each["event"] == "sent" and each["what"] == "told" and at <= each["at"] <= until
        for each in turn.entries
    )


def _openings(entries: Sequence[Entry]) -> list[tuple[Entry, Entry]]:
    """Each session that opened in ``entries``, with what it was opened with."""
    asked: dict[str, Entry] = {}
    found = []
    for each in entries:
        if each["event"] == "opening":
            asked[each["model"]] = each
        elif each["event"] == "opened" and each["model"] in asked:
            found.append((asked[each["model"]], each))
    return found


def _spread(values: Sequence[float]) -> str:
    """The percentiles of ``values``, by the nearest rank."""
    if not values:
        return "none"
    ranked = sorted(values)

    def at(share: float) -> str:
        return f"{ranked[math.ceil(share * len(ranked)) - 1]:.2f}"

    if len(ranked) == 1:
        return f"{ranked[0]:.2f} (one)"
    return (
        f"p50 {at(0.5)}, p95 {at(0.95)}, p99 {at(0.99)}, from {ranked[0]:.2f} to "
        f"{ranked[-1]:.2f} ({len(ranked)})"
    )


def _plain(text: str) -> str:
    """``text`` as two of them are compared: a letter with its marks is written in several ways."""
    return unicodedata.normalize("NFC", text).casefold()


def _words(text: str) -> list[str]:
    return "".join(c if c.isalnum() else " " for c in _plain(text)).split()


def _alike(said: list[str], heard: list[str]) -> float:
    """The share of the words that were said that were written down, in their order."""
    blocks = SequenceMatcher(None, said, heard, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks) / len(said)

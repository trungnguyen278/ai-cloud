# SPDX-License-Identifier: MIT
"""The live test's report: its figures, from logs whose times are known."""

import json
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from ai_cloud.conversation.service.metering import budget_of
from tools.live_test import report, settings
from tools.live_test.report import NOTHING

WANTED, CONVERSATION = settings.load()
MODEL, TRANSCRIBER = CONVERSATION.gemini.model, CONVERSATION.gemini.transcriber


class Logs:
    """Logs in a folder, and the report on them."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._digests: dict[str, str] = {}

    def add(
        self,
        step: str,
        *entries: tuple[float, dict[str, Any]],
        variant: str = "automatic",
        outcome: str = "done",
        date: str = "2026-12-31T12:00:00+00:00",
        digest: str = "asked",
    ) -> None:
        """A conversation of ``entries``, each with its second. A message is of session 1 unless
        it says otherwise."""
        name = f"{step}-{variant}-{len(self._digests) + 1}"
        self._digests[name] = "asked"
        detection = "manual" if variant == "manual" else "automatic"
        begin = {"step": step, "variant": variant, "digest": digest, "detection": detection}
        models = {"model": MODEL, "transcriber": TRANSCRIBER}
        lines = [{"at": 0, "event": "begin", "date": date, **begin, **models}]
        opened = {1: MODEL} | {
            each["session"]: each["model"] for _, each in entries if each.get("event") == "opened"
        }
        for at, each in entries:
            message = {"event": "message", "session": 1, **each}
            message.setdefault("model", opened[message["session"]])
            lines.append({"at": at, **message})
        lines += [{"at": 999, "event": "end", "outcome": outcome}]
        text = "".join(json.dumps(each) + "\n" for each in lines)
        (self._folder / f"{name}.jsonl").write_text(text, "utf-8")

    def section(self, title: str) -> list[str]:
        """What the report has under the heading that begins with ``title``."""
        logs = self._folder.glob("*.jsonl")
        text = report.write(logs, self._digests, WANTED, budget_of(CONVERSATION))
        (found,) = (each for each in text.split("\n## ") if each.startswith(title))
        return [line.removeprefix("- ") for line in found.split("\n")[2:] if line]


@pytest.fixture
def logs(tmp_path: Path) -> Logs:
    return Logs(tmp_path)


def clip(name: str, ends: float = 3, gap: tuple[float, float] = (0, 0)) -> dict[str, Any]:
    """Its speech runs from its first second on."""
    return {"event": "clip", "clip": name, "begins": 1, "ends": ends, "gap": gap}


def session(
    number: int, model: str = MODEL, *, at: float = 0, **how: bool
) -> list[tuple[float, dict[str, Any]]]:
    opening = {"event": "opening", "model": model, "resumes": False, "told": False, **how}
    return [(at, opening), (at, {"event": "opened", "session": number, "model": model})]


def used(tokens: int, *, estimated: bool = False, **more: int) -> dict[str, Any]:
    units = {"input_audio_tokens": tokens, **more}
    return {"event": "used", "model": MODEL, "units": units, "estimated": estimated}


def did(what: str) -> dict[str, Any]:
    return {"event": "did", "what": what}


def reached(what: str = "answer", *, reached: bool = True) -> dict[str, Any]:
    return {"event": "reached", "what": what, "reached": reached}


START, END = {"activity": "ACTIVITY_START"}, {"activity": "ACTIVITY_END"}
VOICE, SENT = {"voice": 48_000}, {"event": "sent", "what": "stop"}
COUNTED = {"ended": True, "status": "IDLE", "usage": {"prompt_token_count": 100}}


def test_nothing_is_said_of_what_was_not_asked(logs: Logs, tmp_path: Path) -> None:
    logs.add("talk", (10, clip("question")), (14, VOICE), digest="of another recording")
    logs.add("talk", (10, clip("question")), (14, VOICE), outcome="failed")
    text = report.write(tmp_path.glob("*.jsonl"), {}, WANTED, budget_of(CONVERSATION))
    assert (text.count("## "), text.count(NOTHING)) == (21, 20)
    assert "0 of 0 conversations held, with no model yet." in text
    # What broke off is told, and was paid for.
    assert "ADR-0033, 7" in text
    assert "closed and refused nothing, in 2 conversations" in text


def test_the_delays_run_from_the_speech_s_end(logs: Logs) -> None:
    logs.add(
        "talk",
        *((10, clip("question")), (11.5, START), (13.8, END), (15, VOICE), (16, COUNTED)),
        # Taken to be over in its middle: its delay is none.
        *((20, clip("english")), (21.5, START), (22, END), (22.5, VOICE), (23, COUNTED)),
        # Never answered, and no speech found.
        (30, clip("mixed")),
        # A pause is no end that comes too soon, but for an answer to it.
        *((40, clip("pause", 9, (3, 6))), (41.5, START), (43.8, END), (44, {"waits": True})),
        *((44.3, {"ended": True}), (46.5, START), (49.8, END), (52, VOICE), (53, COUNTED)),
    )
    assert logs.section("ADR-0033, 4") == [
        "automatic: first output after ACTIVITY_END, from which answer_wait runs: p50 1.20, p95 "
        "2.20, p99 2.20, from 1.20 to 2.20 (2); after the speech itself: p50 2.00, p95 3.00, p99 "
        "3.00, from 2.00 to 3.00 (2)",
        "automatic: no answer at all to 1 of 4",
        "automatic: cut short 1 of 4",
        "automatic: waitingForInput after ACTIVITY_END: 0.20 (one)",
    ]
    assert logs.section("ADR-0033, 1") == [
        "automatic: ACTIVITY_START came before the answer in 3 of 4, p50 0.50, p95 0.50, p99 "
        "0.50, from 0.50 to 0.50 (3) after the speech began; ACTIVITY_END in 3 of 4, p50 0.80, "
        "p95 0.80, p99 0.80, from -1.00 to 0.80 (3) after it ended",
    ]
    assert logs.section("ADR-0033, 2") == [
        "automatic: a wait came in 1 of 1, in one message with its turnComplete in 0; 1.00 (one) "
        "after the speech paused",
        "automatic: a waitingForInput with a turnComplete of its own, before anything else was "
        "said: 1 of 1, from the one to the other 0.30 (one) (below nought, the turnComplete came "
        "first, and verdict_wait is to be more)",
        "automatic: from the wait to the next speech's start: 2.50 (one)",
        "automatic: 1 of 1 in the order: ACTIVITY_START, ACTIVITY_END, waitingForInput, "
        "turnComplete, ACTIVITY_START, ACTIVITY_END, voice, turnComplete IDLE",
    ]
    assert logs.section("ADR-0033, 8")[0] == (
        "automatic: 3 of 4 speeches found before their answer, 1 cut short, 3 answered, 0 of 4 "
        "with a word that a right answer has"
    )


def test_a_speech_that_is_found_after_its_answer_is_not_found(logs: Logs) -> None:
    logs.add("talk", (10, clip("question")), (14, VOICE), (14.5, START), (14.6, END))
    assert logs.section("ADR-0033, 1") == [
        "automatic: ACTIVITY_START came before the answer in 0 of 1, none after the speech "
        "began; ACTIVITY_END in 0 of 1, none after it ended"
    ]
    assert "automatic: 0 of 1 speeches found" in logs.section("ADR-0033, 8")[0]


def test_an_answer_before_the_speech_s_end_cuts_it(logs: Logs) -> None:
    logs.add("talk", (10, clip("pause", 9, (3, 6))), (12, {"ended": True}), (14.5, VOICE))
    assert "1 cut short, 1 answered" in logs.section("ADR-0033, 8")[0]
    # It has no end of its own, that words could come after.
    assert "after its turnComplete in 0 of 0" in logs.section("ADR-0033, 5")[1]


def test_a_wait_goes_with_the_end_nearest_to_it(logs: Logs) -> None:
    logs.add(
        "talk",
        *((10, clip("pause", 9, (3, 6))), (12, {"ended": True}), (14, {"waits": True})),
        *((14.3, {"ended": True}), (22, VOICE), (22.1, VOICE), (23, COUNTED)),
    )
    apart, _, order = logs.section("ADR-0033, 2")[1:]
    assert "before anything else was said: 1 of 1, from the one to the other 0.30 (one)" in apart
    assert order == (
        "automatic: 1 of 1 in the order: turnComplete, waitingForInput, turnComplete, voice, "
        "turnComplete IDLE"
    )


def test_the_transcriber_s_words_are_what_the_manual_mode_goes_by(logs: Logs) -> None:
    interim = {"interim": "mấy", "session": 2}
    logs.add(
        "talk",
        *(*session(1), *session(2, TRANSCRIBER)),
        *((10, clip("question")), (11.4, interim), (11.9, interim)),
        *((13.5, {"heard": "vì sao trời màu xanh", "session": 2}), (15, VOICE), (16, COUNTED)),
        (17, {"session": 2, "usage": {"prompt_token_count": 420}}),
        *((20, clip("english")), (23.6, {"heard": "what is", "session": 2}), (24, VOICE)),
        variant="manual",
    )
    delays = logs.section("ADR-0033, 4")
    assert delays[0].startswith("manual: first output after the transcript, from which")
    assert "from 0.40 to 1.50 (2); after the speech itself" in delays[0]
    assert delays[-1].endswith("which lead is to be more than: 0.40 (one)")
    # A transcript with no words before it has no start.
    assert logs.section("ADR-0033, 8")[0].startswith("manual: 1 of 2 speeches found")
    assert logs.section("ADR-0033, 1") == [NOTHING]
    assert logs.section("ADR-0034, 1") == [
        "its sessions told what they took in 1 of 1 conversations, in 1 messages, whose tokens of "
        "input add up to 420, in 999 seconds of conversations"
    ]
    # Five of the seven words of the one, and two of the six of the other.
    assert logs.section("ADR-0017, 9: the languages") == [
        "manual, question: 71% of its words written down, 71% at the least, of 1",
        "manual, english: 33% of its words written down, 33% at the least, of 1",
    ]


def test_a_stop_is_measured_from_when_it_was_asked(logs: Logs) -> None:
    long = (10, clip("long")), (13.5, END), (14, VOICE)
    stop = (16, reached()), (16, did("stop")), (16.1, SENT)
    logs.add(
        "over",
        *(*long, (14, {"generated": True}), *stop, (16.5, VOICE), (16.6, {"interrupted": True})),
        *((16.8, COUNTED), (19, reached("quiet"))),
        *((20, clip("question")), (24, VOICE), (25, COUNTED)),
        *((30, clip("long")), (34, VOICE), (36, reached()), (36, did("stop")), (36.1, SENT)),
        *(
            (36.2, VOICE),
            (36.25, {"generated": True}),
            (36.3, VOICE),
            (40, clip("question")),
            (44, did("close")),
            (44, SENT),
        ),
    )
    assert logs.section("ADR-0033, 3") == [
        "automatic: asked to stop 2 of 2 answers. The turn ended, with the answer not whole, in "
        "0, after none, with an interrupted in 0; the answer went on until it was whole in 1; it "
        "was whole before it was asked to stop in 1; no end was seen in 0",
        "automatic: voice that still came, in seconds of it: where the turn ended, none; where it "
        "went on, or no end was seen, 2.00 (one)",
        "automatic: the next question was answered in 1 of 2",
        "whether a stop leaves nothing in the history (ADR-0017, 9) is not asked here",
    ]
    assert logs.section("ADR-0034, 7") == [
        "automatic, in a speech: told to stop, the turn ended in 0 of 1, after none; its count "
        "came in 0, after none, which count_timeout is to be more than",
        "automatic, in an answer: told to stop, the turn ended in 0 of 0, after none; its count "
        "came in 0, after none, which count_timeout is to be more than; 2 more came to their own "
        "end, and tell nothing of it",
    ]


def test_only_a_turn_that_ends_before_its_answer_is_whole_was_stopped(logs: Logs) -> None:
    long = (10, clip("long")), (14, VOICE), (16, reached()), (16, did("stop")), (16.1, SENT)
    ends = (16.6, {"interrupted": True}), (17.1, {"ended": True})
    # The count comes in a message of its own.
    count = {"usage": {"prompt_token_count": 100}}
    logs.add("over", *long, (16.2, VOICE), (16.3, count), *ends, (18.1, count))
    logs.add("over", *long, (16.4, count), (16.9, count), (20, VOICE))
    # Elsewhere it says that an answer is whole.
    logs.add("talk", (10, clip("question")), (14, VOICE), (15, {"generated": True}), (15, COUNTED))
    stopped, voices = logs.section("ADR-0033, 3")[:2]
    assert "not whole, in 1, after 1.00 (one), with an interrupted in 1; " in stopped
    assert "until it was whole in 0; " in stopped
    assert stopped.endswith("no end was seen in 1")
    assert "where the turn ended, 1.00 (one); where it went on, or no end was seen, 1" in voices
    assert logs.section("ADR-0034, 7") == [
        "automatic, in an answer: told to stop, the turn ended in 1 of 2, after 1.00 (one); its "
        "count came in 1, after 2.00 (one), which count_timeout is to be more than"
    ]


def test_a_model_that_never_says_that_an_answer_is_whole_tells_of_no_stop(logs: Logs) -> None:
    long = (10, clip("long")), (14, VOICE), (16, reached()), (16, did("stop")), (16.1, SENT)
    logs.add("over", *long, (20, VOICE), (27, COUNTED))
    stopped, _, _, untold, _ = logs.section("ADR-0033, 3")
    assert "with the answer not whole, in 0, after none" in stopped
    assert stopped.endswith("no end was seen in 1")
    assert untold == (
        "no generationComplete came in any conversation, so that nothing tells an answer that was "
        "stopped from one that came to its own end"
    )
    assert logs.section("ADR-0034, 7") == [untold]


def test_a_barge_in_is_not_answered_by_the_words_of_what_it_cut_into(logs: Logs) -> None:
    logs.add(
        "over",
        *((10, clip("long")), (14, VOICE), (16, reached()), (16, clip("barge"))),
        *((16.5, {"said": "Con rồng có bốn chân"}), (17.5, {"interrupted": True})),
        # The last of them comes until its turn ends.
        *((17.6, {"said": "và bốn cánh."}), (17.8, {"said": "Bốn!"}), (17.8, {"ended": True})),
        *((21, VOICE), (21, {"said": "Bằng năm."}), (22, COUNTED)),
    )
    assert "0 of 1 with a word" in logs.section("ADR-0033, 8")[0]


def test_a_wait_s_own_end_comes_before_anything_else_is_said(logs: Logs) -> None:
    waits = (10, clip("pause", 9, (3, 6))), (14, {"waits": True})
    # Of the next speech, whose answer is yet to come, and of an answer to half of it.
    logs.add("talk", *waits, (16.5, START), (17, {"ended": True}), (22, VOICE), (23, COUNTED))
    logs.add("talk", *waits, (15, VOICE), (16, COUNTED), (16.5, START))
    assert (
        "before anything else was said: 0 of 2, from the one to the other none"
        in (logs.section("ADR-0033, 2")[1])
    )


def test_a_session_that_is_lost_unasked_is_no_silence_of_the_model_s(logs: Logs) -> None:
    lost = {"event": "lost", "session": 1, "code": 1011, "words": "Internal error"}
    logs.add("talk", (10, clip("question")), (14, VOICE), (20, clip("english")), (21, lost))
    # The connection that the conversation's own end closes is not lost.
    ends = (40, did("close")), (40.5, lost)
    logs.add("others", (10, clip("television")), (12, lost), (20, clip("aside")), *ends)
    assert logs.section("ADR-0033, 4")[0] == (
        "automatic: a session was lost, unasked, in 1 of 2, which are in no other figure of this "
        "variant"
    )
    assert "automatic: no answer at all to 0 of 1" in logs.section("ADR-0033, 4")
    assert logs.section("ADR-0017, 9: what is not") == [
        "automatic, aside: silent to 1 of 1, with a turnComplete in 0, of status none",
        "automatic, television: the session was lost in 1 more",
    ]


def test_the_transcriber_s_messages_are_none_of_the_model_s(logs: Logs) -> None:
    own = {"session": 2}
    ends = {"generated": True, "ended": True, "status": "IDLE"} | own
    logs.add(
        "others",
        *(*session(1), *session(2, TRANSCRIBER), (10, clip("television"))),
        *((13, {"heard": "tin tức"} | own), (13.1, ends)),
        *((30, clip("question")), (33.5, {"heard": "vì sao"} | own), (33.6, ends)),
        *((35, VOICE), (36, COUNTED)),
        variant="manual",
    )
    assert logs.section("ADR-0017, 9: what is not") == [
        "manual, television: silent to 1 of 1, with a turnComplete in 0, of status none"
    ]
    assert logs.section("ADR-0034, 8")[0].startswith("0 of 1 turnComplete came with no count")


def test_a_voice_that_comes_after_a_stop_in_a_speech_is_of_no_answer(logs: Logs) -> None:
    logs.add("resumed", (10, clip("question")), (12, did("close")), (12, SENT), (12.5, VOICE))
    assert logs.section("ADR-0034, 7") == [
        "automatic, in a speech: told to stop, the turn ended in 0 of 1, after none; its count "
        "came in 0, after none, which count_timeout is to be more than"
    ]


def test_an_answer_that_is_cut_into_is_not_the_next_one_s(logs: Logs) -> None:
    logs.add(
        "over",
        *((10, clip("long")), (14, VOICE), (16, reached())),
        # The story's voice still comes until it is interrupted.
        *((16, clip("barge")), (16.5, VOICE), (17.5, {"interrupted": True}), (19.8, END)),
        *((21, VOICE), (21, {"said": "Bằng Bốn."}), (22, COUNTED)),
        *((30, clip("long")), (34, VOICE), (36, reached())),
        *((36, clip("barge")), (36.5, VOICE)),
    )
    delays = logs.section("ADR-0033, 4")
    # The barge ends at 19, and its answer comes at 21; no answer to the second.
    assert "after the speech itself: p50 1.00, p95 2.00, p99 2.00, from 1.00" in delays[0]
    assert delays[1] == "automatic: no answer at all to 1 of 4"
    assert "1 of 2 with a word" in logs.section("ADR-0033, 8")[0]


@pytest.mark.parametrize(
    ("entries", "goes_on"),
    [
        ([reached()], True),
        ([reached(reached=False)], False),
        ([reached(), {"at": 16, **did("stop")}, reached("quiet")], False),
        ([reached(), {"at": 16, **did("stop")}, reached("quiet", reached=False)], True),
        # What waited for something else is asked again by the next session.
        ([reached("judging"), {"at": 16, **did("lose")}], False),
        ([], False),
    ],
)
def test_an_answer_goes_on_unless_it_was_over_or_stopped(
    entries: list[dict[str, Any]], goes_on: bool
) -> None:
    turn = report.Turn("long", 10, 11, 13, (0, 0), MODEL, MODEL, 0.3, entries=entries)
    assert turn.goes_on is goes_on


def test_the_transcripts_order_is_told(logs: Logs) -> None:
    logs.add(
        "talk",
        *((10, clip("question")), (14, VOICE), (14.2, {"heard": "vì"}), (14.4, {"heard": "sao"})),
        (15, COUNTED),
        *((15.2, {"said": "Vì"}), (20, clip("english")), (23.5, {"heard": "what"})),
        *((24, VOICE), (24.1, {"said": "Paris"}), (25, COUNTED)),
    )
    assert logs.section("ADR-0033, 5") == [
        "automatic: the last of the person's words, from the first sound of the answer: p50 "
        "-0.50, p95 0.40, p99 0.40, from -0.50 to 0.40 (2)",
        "automatic: an answer's last words came after its turnComplete in 1 of 2, by 0.20 (one)",
    ]


def test_what_a_session_knows_is_told_by_its_answers(logs: Logs) -> None:
    lost = {"event": "lost", "session": 1, "code": 1000, "words": "OK"}
    before = {"usage": {"prompt_token_count": 500, "response_token_count": 90}, "ended": True}
    # A letter with its marks is written in more than one way.
    light = {"said": unicodedata.normalize("NFD", "Do ánh sáng")}
    logs.add(
        "resumed",
        *(*session(1), (5, before), (10, clip("question")), (13.5, reached("judging"))),
        *((13.5, did("lose")), (13.5, lost)),
        *session(2, at=14, resumes=True),
        *((15, VOICE | {"session": 2}), (15, light | {"session": 2})),
        (16, COUNTED | {"session": 2}),
        *((20, clip("pause", 9, (3, 6))), (24.5, did("lose"))),
        # No handle came of the session before.
        *session(3, at=25, told=True),
        *((32, VOICE | {"session": 3}), (32, {"said": "Không rõ", "session": 3})),
        (33, COUNTED | {"session": 3}),
        # It answers before the question was written down.
        *((40, clip("question")), (43, VOICE), (44, reached("judging", reached=False))),
        *((50, clip("question")), (53, VOICE), (54, reached("judging", reached=False))),
    )
    # A session that is told what was said resumes nothing.
    told = COUNTED | {"session": 2}
    logs.add("told", *session(1), (5, before), *session(2, told=True), (16, told))
    assert logs.section("ADR-0033, 6") == [
        "resumed: the moment to lose the session, a question written down and not yet answered, "
        "never came in 2 of 3",
        "resumed by its handle, the last question, asked by its words: answered 1 of 1, after "
        "1.50 (one), with a word that a right answer has in 1",
        "told what was said, a sentence cut in two: answered 1 of 1, after 3.00 (one), with a "
        "word that a right answer has in 0",
    ]
    assert logs.section("ADR-0034, 2") == [
        "resumed: 100 tokens of input, where the session before had 500 in its last count, and "
        "gave 90"
    ]
    # What was broken off tells no delay.
    assert "of 1" in logs.section("ADR-0033, 4")[1]
    # The close that it asked for itself is none of Google's.
    assert logs.section("ADR-0033, 7") == ["Google closed and refused nothing, in 2 conversations"]


def test_a_sentence_that_is_asked_again_by_its_words_says_nothing_of_the_handle(logs: Logs) -> None:
    cut = (20, clip("pause", 9, (3, 6))), (24.5, did("lose")), *session(2, at=25, resumes=True)
    answer = (32, VOICE | {"said": "Mướp", "session": 2}), (33, COUNTED | {"session": 2})
    again = {"event": "sent", "session": 2, "what": "told"}
    logs.add("resumed", *session(1), *cut, (25, again), *answer)
    # Neither what was told before the loss or after the answer, nor a stop, is of it.
    (speech, lost, opening, opened), (voice, end) = cut, answer
    logs.add(
        "resumed",
        *(*session(1), speech, (22, again | {"session": 1}), lost, opening, opened),
        *((25, SENT | {"session": 2}), voice, (32.5, again), end),
    )
    right = "answered 1 of 1, after 3.00 (one), with a word that a right answer has in 1"
    assert logs.section("ADR-0033, 6") == [
        "resumed by its handle, a sentence cut in two, its first half asked again by its words: "
        + right,
        f"resumed by its handle, a sentence cut in two, known by the handle alone: {right}",
    ]


def test_the_session_that_answered_is_the_one_told_of(logs: Logs) -> None:
    logs.add(
        "resumed",
        # Its handle served no longer, and the one after the answer is of no matter to it.
        *((10, clip("question")), (13, did("lose"))),
        *(*session(2, at=14, resumes=True), *session(3, at=15, told=True)),
        *((16, VOICE | {"session": 3}), *session(4, at=18, resumes=True)),
        # None came after this one was lost.
        *((30, clip("question")), *session(5, at=31, told=True), (33, did("lose"))),
    )
    logs.add(
        "resumed",
        *((10, clip("question")), (13, did("lose")), *session(2, at=14, resumes=True)),
        *(*session(3, TRANSCRIBER, at=14.5), (17, VOICE | {"session": 2})),
        variant="manual",
    )
    asked = "the last question, asked by its words: answered"
    right = "with a word that a right answer has in 0"
    assert logs.section("ADR-0033, 6") == [
        f"resumed by its handle, {asked} 1 of 1, after 4.00 (one), {right}",
        f"told what was said, {asked} 1 of 1, after 3.00 (one), {right}",
        f"with no session after it, {asked} 0 of 1, after none, {right}",
    ]


def test_google_s_closes_are_counted_and_not_repeated(logs: Logs) -> None:
    lost = {"event": "lost", "session": 1, "code": 1011, "words": "Exceeded your QUOTA of a@b.c"}
    refused = {"event": "refused", "model": MODEL, "code": 429, "words": "Resource exhausted"}
    logs.add("quota", (4, used(10)), (5, lost), outcome="limit")
    logs.add("talk", (5, lost), (6, refused), outcome="failed")
    logs.add("talk", (5, did("lose")), (5, lost), (6, lost | {"code": None, "words": "OSError"}))
    assert logs.section("ADR-0033, 7") == [
        "lost with 1011, its reason with quota: 2",
        "refused with 429, its reason with exhausted: 1",
        "lost with None: 1",
        "the engine ended 1 conversations limit_reached",
        "what Google said each time is in the logs, `words`, which this does not repeat",
    ]


def test_an_answer_in_several_turns_has_each_one_s_count(logs: Logs) -> None:
    logs.add("talk", (10, clip("question")), (14, COUNTED))
    assert logs.section("ADR-0034, 3") == [
        "no turn was seen to end with IN_PROGRESS: this stays open"
    ]
    going_on = COUNTED | {"status": "IN_PROGRESS"}
    logs.add("talk", (10, clip("question")), (14, going_on), (15, {"ended": True, **going_on}))
    logs.add("talk", (10, clip("question")), (14, {"ended": True, "status": "IN_PROGRESS"}))
    assert logs.section("ADR-0034, 3") == [
        "3 turns ended with IN_PROGRESS, 2 with a count of their own, whose tokens of input are "
        "100, 100"
    ]


def test_each_day_s_tokens_are_added_up_as_google_s_day_has_them(logs: Logs) -> None:
    # Midnight in Los Angeles is at 08:00 of UTC.
    late = "2026-12-31T07:59:00+00:00"
    logs.add("talk", (30, used(1000)), (90, used(2000, output_audio_tokens=100)), date=late)
    logs.add("talk", (5, used(500, estimated=True)), outcome="failed")
    input_audio = CONVERSATION.prices[MODEL].input_audio / 1e6
    output_audio = CONVERSATION.prices[MODEL].output_audio / 1e6
    assert logs.section("ADR-0034, 4")[:-1] == [
        f"2026-12-30 in America/Los_Angeles, {MODEL}, counted: 1000 input_audio_tokens; "
        f"${1000 * input_audio:.4f} at list prices",
        f"2026-12-31 in America/Los_Angeles, {MODEL}, counted: 2000 input_audio_tokens, 100 "
        f"output_audio_tokens; ${2000 * input_audio + 100 * output_audio:.4f} at list prices",
        f"2026-12-31 in America/Los_Angeles, {MODEL}, estimated: 500 input_audio_tokens; "
        f"${500 * input_audio:.4f} at list prices",
    ]
    assert logs.section("ADR-0034, 6")[0] == (
        "1 turns were never counted, and are estimated at 500 tokens in all"
    )


@pytest.mark.parametrize(
    ("tokens", "outcome", "says"),
    [
        (40_000, "limit", "as it would where a minute counts the session again at each turn"),
        (
            65_001,
            "done",
            "so a minute does not count the session again, or 65000 is not this key's limit",
        ),
        # Of Google's own minutes, each may hold one of the two.
        (65_000, "done", "which tells nothing: they are no more than twice 65000"),
        (30_000, "limit", "though they are no more than 65000: another limit, or another count"),
    ],
)
def test_the_fullest_minute_says_what_a_minute_counts(
    logs: Logs, tokens: int, outcome: str, says: str
) -> None:
    logs.add("quota", *((at, used(tokens)) for at in (10, 65, 125, 190)), outcome=outcome)
    # One that was refused before it was asked anything tells nothing.
    logs.add("quota", outcome="limit")
    logs.add("quota", (10, clip("question")), (14, VOICE), (15, used(1)))
    assert logs.section("ADR-0033, 4") == [NOTHING]
    line, _, reads = logs.section("ADR-0034, 5")
    assert "the **rate limit** above" in reads
    usage, rate = logs.section("To read at Google's")
    assert "https://aistudio.google.com/usage has of 2026-12-31, for" in usage
    assert "https://aistudio.google.com/rate-limit" in rate
    # Of two turns, never of three.
    assert (
        f"4 turns were counted or estimated, with {2 * tokens} tokens of input in their fullest"
        in line
    )
    assert line.endswith(says)


def test_a_turn_that_was_never_counted_is_no_evidence_of_a_minute(logs: Logs) -> None:
    # The engine's estimate, before any count: a token for each letter of the instructions.
    never = used(180_000, estimated=True)
    logs.add("quota", (10, never), outcome="limit")
    logs.add("quota", *((at, never) for at in (10, 20, 30)))
    logs.add("quota", (10, never), (20, used(30_000)), (30, never), outcome="limit")
    first, second, third, _ = logs.section("ADR-0034, 5")
    nothing = "and counted no turn of it, which tells nothing of a minute"
    assert first == f"Google closed it for its quota, {nothing}"
    assert second == f"Google closed nothing for its quota, {nothing}"
    # At the last count's tokens, twice.
    assert "with 60000 tokens" in third
    assert third.endswith("no more than 65000: another limit, or another count")


def test_what_was_held_stays_held_though_it_was_asked_again_and_broke_off(
    logs: Logs, tmp_path: Path
) -> None:
    logs.add("talk", (10, clip("question")), (15, COUNTED))
    logs.add("talk", (10, clip("question")), (14, VOICE), (15, COUNTED))
    log, again = sorted(tmp_path.glob("*.jsonl"))
    held = again.read_text("utf-8")
    again.unlink()
    # Held, held again with an answer, and begun once more.
    log.write_text(log.read_text("utf-8") + held + held.splitlines(keepends=True)[0], "utf-8")
    assert ", 1 answered, " in logs.section("ADR-0033, 8")[0]


def test_a_count_that_comes_after_its_end_is_told(logs: Logs) -> None:
    bare = {"ended": True, "status": "IDLE"}
    count = {"usage": {"prompt_token_count": 100}}
    logs.add(
        "talk",
        (10, COUNTED),
        (20, bare),
        (20.4, count),
        (21, count),
        (30, bare),
        (40, COUNTED),
        (41, count),
    )
    assert logs.section("ADR-0034, 8") == [
        "2 of 4 turnComplete came with no count; a count came in a later message after 1 of "
        "them, by 0.40 (one)"
    ]


def test_what_is_not_for_the_device_is_to_have_no_answer(logs: Logs) -> None:
    logs.add(
        "others",
        *((10, clip("aside")), (14, {"ended": True, "status": "IDLE"})),
        *((20, clip("television")), (24, VOICE), (25, COUNTED)),
    )
    logs.add("others", (10, clip("aside")))
    assert logs.section("ADR-0017, 9: what is not") == [
        "automatic, aside: silent to 2 of 2, with a turnComplete in 1, of status IDLE 1",
        "automatic, television: silent to 0 of 1, with a turnComplete in 0, of status none",
    ]


def test_a_goodbye_is_understood_from_nothing_else(logs: Logs) -> None:
    goodbye = {"calls": ["end_conversation"]}
    logs.add("talk", (10, clip("question")), (14, goodbye), (20, clip("goodbye")), (24, goodbye))
    logs.add("talk", (20, clip("goodbye")), (24, VOICE))
    assert logs.section("ADR-0017, 9: the goodbye") == [
        "automatic: the model called to end the conversation in 1 of 2, and spoke in 1; it called "
        "so after 1 other clips"
    ]


def test_a_call_that_is_whole_leaves_its_turn_to_be_stopped(logs: Logs) -> None:
    called = (13, {"calls": ["end_conversation"]}), (13.1, {"generated": True})
    logs.add(
        "goodbye", (10, clip("goodbye")), *called, (15, did("close")), (15, SENT), (17, COUNTED)
    )
    assert logs.section("ADR-0034, 7") == [
        "automatic, after the goodbye's call: told to stop, the turn ended in 1 of 1, after 2.00 "
        "(one); its count came in 1, after 2.00 (one), which count_timeout is to be more than"
    ]


def test_google_s_leave_is_told_with_the_session_after_it(logs: Logs) -> None:
    opened = {"event": "opened", "session": 2, "model": MODEL}
    leaves, asks = (3500, {"leaves_in": "50s"}), (3501, clip("question"))
    logs.add(
        "hour", *session(1), leaves, asks, (3505.25, opened), (3506, VOICE | {"voice": 96_000})
    )
    logs.add("hour", *session(1), leaves, asks)
    logs.add("hour", *session(1))
    assert logs.section("ADR-0017, 9: GoAway") == [
        "it came 3500 seconds into the session, 50s before the close; the next session was open "
        "5.25 seconds after it, and the question asked meanwhile was answered",
        "it came 3500 seconds into the session, 50s before the close; the next session was open "
        "never after it, and the question asked meanwhile was not answered",
        "none came in 1 sessions, of which the longest lasted 999 seconds",
        "the most voice that came in one clip, of all conversations, was 2 seconds; most long "
        "answers were cut into or stopped",
    ]


def test_google_s_leave_is_timed_from_the_opening_of_its_own_session(logs: Logs) -> None:
    lost = {"event": "lost", "session": 1, "code": 1006, "words": ""}
    logs.add(
        "hour",
        *(*session(1), *session(2, TRANSCRIBER), (300, lost), *session(3, at=301)),
        # The transcriber's next session is not the model's.
        *((900, {"leaves_in": "50s", "session": 3}), *session(4, TRANSCRIBER, at=901)),
        *session(5, at=940),
    )
    logs.add("hour", *session(1), (300, lost), *session(2, at=301))
    leaves, none, _ = logs.section("ADR-0017, 9: GoAway")
    assert leaves.startswith("it came 599 seconds into the session, 50s before the close; ")
    assert "the next session was open 40.00 seconds after it" in leaves
    assert none == "none came in 2 sessions, of which the longest lasted 698 seconds"

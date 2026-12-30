# SPDX-License-Identifier: MIT
"""The live test's conversations, held with the double of Gemini Live (tests/live_model.py)."""

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from gemini import Brief, LiveApi, live_api
from google.genai import types
from google.genai.live import AsyncLive, AsyncSession
from live_model import HANDLE, KEY, QUOTA, RATE, Model, at, recorded, small, spending, tone

from ai_cloud.conversation.adapters.gemini import VOICE_RATE
from ai_cloud.conversation.domain.budget import Kind, Use
from ai_cloud.conversation.domain.speech import (
    Finished,
    Heard,
    SpeechEnded,
    SpeechStarted,
    Voice,
    Waits,
)
from ai_cloud.conversation.service.metering import budget_of
from tools.live_test import report
from tools.live_test.clips import Clip
from tools.live_test.steps import Act, Run, runs
from tools.live_test.talk import MINUTE, Log, Spending, Talk, Tap, _Tapped, hold, read

pytestmark = pytest.mark.anyio

WANTED, CONVERSATION = small()


@pytest.fixture
async def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LiveApi]:
    async with live_api(tmp_path) as (api, certificate):
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        yield api


async def held(
    api: LiveApi, name: str, path: Path, spent: Spending | None = None, **does: Any
) -> tuple[str, list[dict[str, Any]], Run]:
    """How the conversation ``name`` ended, its log, and what it asked of a model that ``does`` what
    nobody hopes for."""
    clips = recorded(WANTED)
    run = next(r for r in runs(WANTED, at(CONVERSATION, api), clips) if r.name == name)
    log = Log(path / "log.jsonl", KEY)
    model = Model(api, WANTED)
    for what, how in does.items():
        setattr(model, what, how)
    async with model.answering():
        outcome = await hold(run, WANTED, KEY, clips, log, spent or spending(CONVERSATION))
    log.close()
    return outcome, read(path / "log.jsonl")[-1], run


def section(path: Path, run: Run, title: str) -> str:
    """What the report says of ``run``, under the heading that begins with ``title``."""
    logs, digests = [path / "log.jsonl"], {"log": run.digest}
    text = report.write(logs, digests, WANTED, budget_of(CONVERSATION))
    (found,) = (each for each in text.split("\n## ") if each.startswith(title))
    return found


async def test_a_stop_that_is_ignored_is_none(api: LiveApi, tmp_path: Path) -> None:
    outcome, entries, run = await held(api, "over-automatic-1", tmp_path, obeys=False)
    assert outcome == "done"
    assert "stop" in [each["what"] for each in events(entries, "sent")]
    said = section(tmp_path, run, "ADR-0033, 3")
    assert "asked to stop 1 of 1 answers. The turn ended, with the answer not whole, in 0," in said
    assert "the answer went on until it was whole in 1;" in said
    assert "1 more came to their own end" in section(tmp_path, run, "ADR-0034, 7")


async def test_a_stop_s_end_that_comes_late_is_waited_for(api: LiveApi, tmp_path: Path) -> None:
    # Past the quiet after which the next clip is played.
    _, _, run = await held(api, "over-automatic-1", tmp_path, late=0.25)
    assert "in an answer: told to stop, the turn ended in 2 of 2, after p50" in section(
        tmp_path, run, "ADR-0034, 7"
    )


@pytest.mark.parametrize(
    ("after", "how"), [(1, "resumed by its handle"), (99, "told what was said")]
)
async def test_a_session_without_a_handle_yet_resumes_nothing(
    api: LiveApi, tmp_path: Path, after: int, how: str
) -> None:
    """The plain question before the first loss gives a handle the time to come."""
    outcome, _, run = await held(api, "resumed-automatic-1", tmp_path, handle_after=after)
    assert outcome == "done"
    said = section(tmp_path, run, "ADR-0033, 6")
    assert f"{how}, the last question, asked by its words: answered 1 of 1" in said
    assert f"{how}, a sentence cut in two" in said
    assert "never came in 0 of 1" in said


async def test_the_transcriber_s_ends_and_counts_are_none_of_the_model_s(
    api: LiveApi, tmp_path: Path
) -> None:
    # It tells its use more often than the quiet lasts after which the next clip is played.
    outcome, entries, run = await held(api, "others-manual-1", tmp_path, mute=True, tells=0.04)
    assert outcome == "done"
    assert len(events(entries, "clip")) == 3
    silent = section(tmp_path, run, "ADR-0017, 9: what is not")
    assert "television: silent to 1 of 1, with a turnComplete in 0, of status none" in silent
    assert "0 of 1 turnComplete came with no count" in section(tmp_path, run, "ADR-0034, 8")
    assert "in 1 of 1 conversations" in section(tmp_path, run, "ADR-0034, 1")


def events(entries: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [each for each in entries if each["event"] == name]


@pytest.mark.parametrize("name", ["talk-automatic-1", "talk-manual-1"])
async def test_every_clip_is_played_once_the_one_before_was_answered(
    api: LiveApi, tmp_path: Path, name: str
) -> None:
    connect = AsyncLive.connect
    outcome, entries, run = await held(api, name, tmp_path)
    assert outcome == "done"
    assert (entries[0]["event"], entries[0]["digest"]) == ("begin", run.digest)
    assert (entries[-1]["event"], entries[-1]["outcome"]) == ("end", "done")
    assert [each["clip"] for each in events(entries, "clip")] == [act.clip for act in run.acts]
    ends = [each["at"] for each in events(entries, "message") if each.get("ended")]
    for clip in events(entries, "clip")[1:]:
        # A log's times are rounded, to a thousandth of a second each.
        rested = min(clip["at"] - end for end in ends if end < clip["at"])
        assert WANTED.rest - 0.002 < rested < WANTED.patience
    # The test's own hold on the SDK ends with it.
    assert AsyncLive.connect is connect
    text = (tmp_path / "log.jsonl").read_text("utf-8")
    assert KEY not in text
    assert HANDLE not in text


async def test_a_lost_session_is_followed_by_one_that_is_resumed(
    api: LiveApi, tmp_path: Path
) -> None:
    # It is to be lost before it answers, on a busy machine too.
    outcome, entries, _ = await held(api, "resumed-automatic-1", tmp_path, thinks=0.3)
    assert outcome == "done"
    openings = events(entries, "opening")
    assert [(each["resumes"], each["told"]) for each in openings] == [
        (False, False),
        (True, False),
        (True, False),
    ]
    _, first, second, _ = (entries.index(each) for each in events(entries, "clip"))
    # The first is lost once its speech is over and before it is answered, the second within it.
    lost = [entries.index(e) for e in events(entries, "did") if e["what"] == "lose"]
    after = list(enumerate(entries))[first:]
    ended = next(i for i, e in after if e.get("activity") == "ACTIVITY_END")
    assert ended < lost[0] < next(i for i, e in after if e.get("voice"))
    assert any(each.get("voice") for each in entries[lost[0] : second])
    cut = entries[second]
    assert cut["at"] + cut["gap"][0] <= entries[lost[1]]["at"] <= cut["at"] + cut["gap"][1]
    assert [each["reached"] for each in events(entries, "reached")] == [True] * 3


async def test_a_model_without_handles_is_told_what_was_said(api: LiveApi, tmp_path: Path) -> None:
    outcome, entries, _ = await held(api, "told-automatic-1", tmp_path)
    assert outcome == "done"
    assert any(each["told"] for each in events(entries, "opening"))
    assert not any(each["resumes"] for each in events(entries, "opening"))
    assert "told" in [each["what"] for each in events(entries, "sent")]
    # The handles that came are in the log, as there.
    assert any(each.get("handle") for each in events(entries, "message"))


async def test_an_answer_is_cut_into_stopped_and_left(api: LiveApi, tmp_path: Path) -> None:
    outcome, entries, _ = await held(api, "over-automatic-1", tmp_path)
    assert outcome == "done"
    cut, stopped, asked, left = (entries.index(each) for each in events(entries, "clip")[1:])
    assert any(each.get("interrupted") for each in entries[cut:stopped])
    stop = next(each for each in entries[stopped:asked] if each["event"] == "sent")
    assert stop["what"] == "stop"
    assert any(each.get("ended") for each in entries[entries.index(stop) : asked])
    # The last answer is under way as the conversation ends, which waits for its count.
    close = next(i for i, e in enumerate(entries) if e.get("what") == "close")
    assert any(each.get("voice") for each in entries[left:close])
    assert any("usage" in each for each in entries[close:])


async def test_the_last_step_waits_for_google_to_close(api: LiveApi, tmp_path: Path) -> None:
    outcome, entries, _ = await held(api, "hour-automatic-1", tmp_path)
    assert outcome == "done"
    (leaves,) = (i for i, e in enumerate(entries) if "leaves_in" in e and e["session"] == 1)
    (clip,) = events(entries, "clip")
    (reached,) = events(entries, "reached")
    assert (reached["what"], reached["reached"]) == ("leaving", True)
    assert leaves < entries.index(reached) < entries.index(clip)


async def test_a_quota_ends_a_conversation(api: LiveApi, tmp_path: Path) -> None:
    outcome, entries, _ = await held(api, "quota-automatic-1", tmp_path)
    assert outcome == entries[-1]["outcome"] == "limit"
    assert len(events(entries, "clip")) == 3
    assert (events(entries, "lost")[0]["code"], events(entries, "lost")[0]["words"]) == (
        1011,
        QUOTA,
    )


async def test_a_key_that_google_refuses_fails(api: LiveApi, tmp_path: Path) -> None:
    api.refusals = [(1008, f"API key not valid: {KEY}")]
    outcome, entries, _ = await held(api, "talk-automatic-1", tmp_path)
    assert outcome == entries[-1]["outcome"] == "failed"
    (refused,) = events(entries, "refused")
    # A key that Google were to repeat is not in the log.
    assert (refused["code"], refused["words"]) == (1008, "API key not valid: <the key>")
    assert events(entries, "opened") == events(entries, "clip") == []


async def test_a_quota_that_ran_out_before_the_first_clip_is_told(
    api: LiveApi, tmp_path: Path
) -> None:
    api.refusals = [Brief(1011, QUOTA)]
    outcome, _, _ = await held(api, "talk-automatic-1", tmp_path)
    assert outcome == "limit"


async def test_a_conversation_ends_at_the_most_that_it_may_take(
    api: LiveApi, tmp_path: Path
) -> None:
    turn = spending(CONVERSATION)
    outcome, entries, _ = await held(api, "talk-automatic-1", tmp_path / "..", turn)
    assert outcome == "done"
    # Two of its five turns' worth.
    outcome, entries, _ = await held(
        api, "talk-automatic-1", tmp_path, spending(CONVERSATION, most=float(turn.spent) / 5 * 1.5)
    )
    assert outcome == entries[-1]["outcome"] == "bound"
    assert len(events(entries, "clip")) == 2


@pytest.mark.parametrize(
    ("session", "message", "says"),
    [
        (1, {"usage_metadata": {"prompt_token_count": 1}}, False),
        (1, {"session_resumption_update": {"new_handle": "a-handle"}}, False),
        (1, {"server_content": {"turn_complete": True}}, True),
        # The transcriber's: its own ends say nothing, and the person's words do.
        (2, {"server_content": {"turn_complete": True}}, False),
        (2, {"server_content": {"interim_input_transcription": {"text": "vì"}}}, True),
        (2, {"server_content": {"input_transcription": {"text": "Vì sao?"}}}, True),
    ],
)
def test_a_message_says_that_the_conversation_goes_on(
    tmp_path: Path, session: int, message: dict[str, Any], says: bool
) -> None:
    assert (came(tmp_path, session, message).last > 0) is says


@pytest.mark.parametrize("end", ["turn_complete", "interrupted"])
def test_the_voice_of_a_turn_that_ended_is_not_waited_for(tmp_path: Path, end: str) -> None:
    sound = {"data": bytes(20 * VOICE_RATE), "mime_type": "audio/pcm"}
    voice = {"server_content": {"model_turn": {"parts": [{"inline_data": sound}]}}}
    assert came(tmp_path, 1, voice).plays_until > time.monotonic() + 9
    assert came(tmp_path, 1, voice, {"server_content": {end: True}}).plays_until == 0


def came(path: Path, session: int, *messages: dict[str, Any]) -> Tap:
    """What the tap knows once ``messages`` came, of the model that converses in session 1, and of
    the transcriber in session 2."""
    log = Log(path / "log.jsonl", KEY)
    tap = Tap(log, "a-model", handles=True)
    tap.opened = ["a-model", "a-transcriber"]
    for each in messages:
        tap.came(session, types.LiveServerMessage.model_validate(each))
    log.close()
    return tap


class Scripted:
    """An engine that says each of ``script`` at its second."""

    def __init__(self, script: Sequence[tuple[float, object]], tap: Tap) -> None:
        self._script = script
        self._tap = tap
        self._closed = asyncio.Event()
        # The bytes of sound that it was given.
        self.heard = 0

    async def events(self) -> AsyncIterator[object]:
        began = time.monotonic()
        for at_, event in self._script:
            await asyncio.sleep(began + at_ - time.monotonic())
            self._tap.last = time.monotonic()
            if isinstance(event, Voice):
                self._tap.plays(len(event.pcm))
            elif isinstance(event, Finished):
                self._tap.plays_until = 0
            yield event
        await self._closed.wait()

    async def hear(self, pcm: bytes) -> None:
        self.heard += len(pcm)
        await asyncio.sleep(0.005)

    async def interrupt(self, played: float) -> None:
        pass

    async def aclose(self) -> None:
        self._closed.set()


async def driven(
    path: Path,
    act: Act,
    *script: tuple[float, object],
    outcome: str = "done",
    **changes: float,
) -> list[dict[str, Any]]:
    """The log of ``act``, whose speech ends at 0.1 seconds, and of one more clip after it."""
    log = Log(path / "log.jsonl", KEY)
    log.write("begin")
    tap = Tap(log, "a-model", handles=True)
    clips = {"question": Clip("question", tone(0.1, 5000), 0, 0.1)}
    wanted = WANTED.model_copy(update=changes)
    talk = Talk(wanted, Scripted(script, tap), tap, log, clips, spending(CONVERSATION))
    assert await talk.hold([act, Act("question")], set()) == outcome
    log.close()
    return read(path / "log.jsonl")[0]


def before_the_next(entries: list[dict[str, Any]]) -> list[str]:
    """What the engine had said once the second clip began."""
    second = entries.index(events(entries, "clip")[1])
    return [each["what"] for each in events(entries[:second], "engine")]


async def test_a_clip_waits_while_a_speech_is_under_way(tmp_path: Path) -> None:
    said = [(0.05, SpeechStarted()), (0.2, Waits()), (0.5, SpeechEnded()), (0.55, Finished())]
    entries = await driven(tmp_path, Act("question"), *said)
    assert before_the_next(entries) == ["SpeechStarted", "Waits", "SpeechEnded", "Finished"]


async def test_a_clip_waits_past_what_was_said_of_a_pause_in_the_one_before(tmp_path: Path) -> None:
    entries = await driven(tmp_path, Act("question"), (0, Waits()), (0.5, Finished()))
    assert before_the_next(entries) == ["Waits", "Finished"]


async def test_a_clip_waits_until_a_voice_that_came_at_once_is_played(tmp_path: Path) -> None:
    second = Voice(bytes(2 * VOICE_RATE))
    entries = await driven(tmp_path, Act("question"), (0.2, second), (1.1, Finished()))
    assert before_the_next(entries) == ["Finished"]


async def test_the_voice_of_the_answer_before_is_no_answer(tmp_path: Path) -> None:
    voices = [(at_, Voice(b"")) for at_ in (0, 0.05, 0.4)]
    entries = await driven(tmp_path, Act("question", "answer"), *voices)
    (reached,) = events(entries, "reached")
    assert reached["reached"]
    assert reached["at"] >= 0.4


async def test_a_clip_that_never_comes_to_its_end_is_given_up(tmp_path: Path) -> None:
    ever = [(at_ / 50, Finished()) for at_ in range(1, 200)]
    # Its rest is longer than all of it, so that no stall of a busy machine is taken for one.
    changes = {"long_answer": 0.3, "rest": 2}
    entries = await driven(tmp_path, Act("question"), *ever, outcome="stuck", **changes)
    assert len(events(entries, "clip")) == 1


async def test_a_turn_that_is_stopped_has_the_time_to_be_counted(tmp_path: Path) -> None:
    said = [(0.15, Voice(b"")), (0.5, Finished())]
    act = Act("question", "answer", "stop")
    entries = await driven(tmp_path, act, *said, count_timeout=0.6)
    assert before_the_next(entries) == ["Finished"]


async def test_a_story_that_does_not_stop_is_cut_into(tmp_path: Path) -> None:
    story = [(0.15 + at_ / 50, Voice(b"")) for at_ in range(80)]
    # It ends after the clip would have been given up, had it not been asked to stop.
    changes = {"into": 0.5, "long_answer": 0.7, "patience": 0.2}
    entries = await driven(tmp_path, Act("question", "answer", "stop"), *story, **changes)
    answer, quiet = events(entries, "reached")
    assert (answer["reached"], quiet["what"], quiet["reached"]) == (True, "quiet", False)
    assert quiet["at"] - answer["at"] == pytest.approx(0.7, abs=0.2)


async def test_the_sound_is_given_as_fast_as_it_lasts(tmp_path: Path) -> None:
    """Whatever the engine, or the system's clock, takes of each piece's time."""
    log = Log(tmp_path / "log.jsonl", KEY)
    tap = Tap(log, "a-model", handles=True)
    engine = Scripted([], tap)
    talk = Talk(WANTED, engine, tap, log, {}, spending(CONVERSATION))
    playing = asyncio.create_task(talk._play())
    began = time.monotonic()
    await asyncio.sleep(1.5)
    seconds = time.monotonic() - began
    playing.cancel()
    log.close()
    assert engine.heard / (2 * RATE) == pytest.approx(seconds, abs=0.08)


async def test_an_answer_that_is_over_cannot_be_cut_into(tmp_path: Path) -> None:
    short = [(0.2, Voice(b"")), (0.25, Finished())]
    entries = await driven(tmp_path, Act("question", "answer"), *short, into=0.4, rest=0.6)
    assert [each["reached"] for each in events(entries, "reached")] == [False]


@pytest.mark.parametrize("last", [SpeechEnded(), Heard("vì sao")])
async def test_a_question_is_judged_once_it_is_over_and_written_down(
    tmp_path: Path, last: object
) -> None:
    first = Heard("vì sao") if isinstance(last, SpeechEnded) else SpeechEnded()
    said = [(0, SpeechStarted()), (0.15, first), (0.4, last)]
    entries = await driven(tmp_path, Act("question", "judging"), *said)
    (reached,) = events(entries, "reached")
    assert reached["reached"]
    assert reached["at"] >= 0.4


def test_a_minute_s_tokens_are_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr("tools.live_test.talk.time.monotonic", lambda: clock[0])
    spent = spending(CONVERSATION)
    for tokens in (400, 300, 200):
        spent.add(
            Use(
                "google",
                CONVERSATION.gemini.model,
                {Kind.INPUT_AUDIO: tokens, Kind.OUTPUT_AUDIO: 9999},
            )
        )
        clock[0] += 10
    # They came 30, 20 and 10 seconds ago.
    assert spent.pause(100, 1000) == 0
    assert spent.pause(101, 1000) == MINUTE - 30
    assert spent.pause(500, 1000) == MINUTE - 30
    assert spent.pause(501, 1000) == MINUTE - 20
    assert spent.pause(2000, 1000) == MINUTE - 10
    clock[0] += MINUTE - 30
    assert spent.pause(500, 1000) == 0
    clock[0] += MINUTE
    assert spent.pause(2000, 1000) == 0


def test_a_log_that_was_broken_off_is_read_as_far_as_it_goes(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text('{"at": 0, "event": "begin"}\n{"at": 1, "eve', "utf-8")
    log = Log(path, KEY)
    log.write("begin", step="talk")
    log.write("end", outcome="done")
    log.close()
    first, second = read(path)
    assert [each["event"] for each in first] == ["begin"]
    assert [each["event"] for each in second] == ["begin", "end"]


async def test_what_a_lost_session_still_says_never_comes(tmp_path: Path) -> None:
    class Closing:
        """A session that still says something once it is told to close, as Google can."""

        def __init__(self) -> None:
            self.closed = asyncio.Event()

        async def close(self) -> None:
            self.closed.set()

        async def receive(self) -> AsyncIterator[types.LiveServerMessage]:
            yield said("before")
            await self.closed.wait()
            yield said("after")

    def said(words: str) -> types.LiveServerMessage:
        content = types.LiveServerContent(output_transcription=types.Transcription(text=words))
        return types.LiveServerMessage(server_content=content)

    log = Log(tmp_path / "log.jsonl", KEY)
    log.write("begin")
    tap, session = Tap(log, "a-model", handles=True), cast(AsyncSession, Closing())
    tap.opened, tap._session = ["a-model"], session
    came = [await tap.lose() async for _ in _Tapped(tap, session, 1).receive()]
    log.close()
    assert len(came) == 1
    assert [each["said"] for each in events(read(tmp_path / "log.jsonl")[0], "message")] == [
        "before"
    ]


def test_a_log_that_was_cut_off_within_a_letter_is_read_up_to_there(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    whole = b'{"at": 0, "event": "begin"}\n{"at": 1, "event": "message"}\n'
    path.write_bytes(whole + '{"at": 2, "said": "Mư'.encode()[:-1])
    assert [entry["at"] for entry in read(path)[0]] == [0, 1]

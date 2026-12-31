# SPDX-License-Identifier: MIT
"""The live test's commands, on a folder of its owner's."""

import asyncio
import errno
import logging
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from gemini import LiveApi, live_api
from live_model import (
    ANSWER,
    HANDLE,
    HEARD,
    KEY,
    QUOTA,
    Model,
    at,
    folder,
    quiet,
    recorded,
    small,
    spending,
    tone,
)

from ai_cloud.conversation.domain.budget import Kind, Use
from tools.live_test import __main__ as commands
from tools.live_test import settings
from tools.live_test.report import NOTHING
from tools.live_test.steps import Run, runs
from tools.live_test.talk import read

if sys.platform == "win32":
    import _winapi

pytestmark = pytest.mark.anyio

WANTED, CONVERSATION = small()
RUNS = [run.name for run in runs(WANTED, CONVERSATION, recorded(WANTED))]


@pytest.fixture(autouse=True)
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the commands ask for a press of Enter with, and get."""
    prompts: list[str] = []

    def press(prompt: str) -> str:
        prompts.append(prompt)
        return ""

    monkeypatch.setattr("builtins.input", press)
    monkeypatch.setattr(settings, "load", lambda: (WANTED, CONVERSATION))
    return prompts


@pytest.fixture
async def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[LiveApi]:
    """The API that ``run`` asks, with no minute to wait for."""
    monkeypatch.setattr(commands, "MINUTE", 0)
    monkeypatch.setattr("tools.live_test.talk.MINUTE", 0)
    async with live_api(tmp_path) as (api, certificate):
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        monkeypatch.setattr(settings, "load", lambda: (WANTED, at(CONVERSATION, api)))
        yield api


async def run(api: LiveApi, *argv: str) -> int:
    """The command, on a loop of its own, as the model answers it on this one."""
    model = Model(api, WANTED)
    async with model.answering():
        return await asyncio.to_thread(commands.main, argv)


def files(path: Path) -> set[str]:
    return {each.relative_to(path).as_posix() for each in path.rglob("*")}


async def test_every_question_is_answered_once(
    api: LiveApi, tmp_path: Path, capsys: pytest.CaptureFixture[str], asked: list[str]
) -> None:
    mine = str(folder(tmp_path / "mine", WANTED))
    assert await run(api, "run", mine) == 0
    out, err = capsys.readouterr()
    assert "Every conversation was held." in out
    assert f"{len(RUNS)} of {len(RUNS)} conversations are left" in out
    assert asked == ["Press Enter to start. "]
    assert {path.stem for path in (tmp_path / "mine" / "logs").iterdir()} == set(RUNS)

    report = (tmp_path / "mine" / "report.md").read_text("utf-8")
    assert f"{len(RUNS)} of {len(RUNS)} conversations held, with gemini-4-live" in report
    assert NOTHING not in report
    for figures in (
        "automatic: asked to stop 1 of 1 answers. The turn ended, with the answer not whole, in 1,",
        "manual: asked to stop 1 of 1 answers. The turn ended, with the answer not whole, in 1,",
        "resumed by its handle, the last question, asked by its words: answered 1 of 1",
        "told what was said, the last question, asked by its words: answered 1 of 1",
        "lost with 1011, its reason with quota: 1",
        "automatic: 13 of 13 speeches found before their answer, 0 cut short, 13 answered",
        "manual: 10 of 10 speeches found before their answer, 0 cut short, 10 answered",
        "manual, television: silent to 1 of 1",
        "manual: the model called to end the conversation in 1 of 1",
    ):
        assert f"\n- {figures}" in report
    # Figures alone: neither what was said, nor how it was, nor what Google said, nor any secret.
    for words in (*ANSWER.split(", "), HEARD, QUOTA):
        assert words.casefold() not in report.casefold()
    for secret in (KEY, HANDLE):
        assert secret not in report + out + err

    # What is answered is not asked again,
    before = api.connections
    assert await run(api, "run", mine) == 0
    assert "Every question is answered." in capsys.readouterr().out
    assert api.connections == before
    # unless it is told to.
    assert await run(api, "run", mine, "--again", "hour") == 0
    assert f"1 of {len(RUNS)} conversations are left" in capsys.readouterr().out
    assert len(read(tmp_path / "mine" / "logs" / "hour-automatic-1.jsonl")) == 2


@pytest.mark.parametrize("command", ["run", "report"])
def test_what_is_missing_is_named_and_nothing_is_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], asked: list[str], command: str
) -> None:
    mine = tmp_path / "mine"
    assert commands.main([command, str(mine)]) == 1
    assert not mine.exists()
    assert "There is no live test in" in capsys.readouterr().err

    folder(mine, WANTED, key=" ")
    (mine / "clips" / "barge.wav").unlink()
    before = files(mine)
    assert commands.main([command, str(mine)]) == 1
    err = capsys.readouterr().err
    assert f'the clips barge, which this records: {commands.COMMAND} record "{mine}"' in err
    assert ("your key: paste it into" in err) is (command == "run")
    assert files(mine) == before

    # The key alone is not enough.
    (mine / "key.txt").write_text(KEY, "utf-8")
    assert commands.main([command, str(mine)]) == 1
    err = capsys.readouterr().err
    assert f'the clips barge, which this records: {commands.COMMAND} record "{mine}"' in err
    assert "your key" not in err
    assert KEY not in err
    assert files(mine) == before
    assert asked == []


@pytest.mark.parametrize("command", ["run", "report"])
def test_a_file_that_is_no_clip_is_told_with_the_command_that_records_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    mine = folder(tmp_path / "mine", WANTED)
    (mine / "clips" / "barge.wav").write_bytes(b"ID3 a phone's own format")
    assert commands.main([command, str(mine)]) == 1
    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("barge.wav is not as this tool records it.")
    assert lines[1:] == [f'{commands.COMMAND} record "{mine}" --again barge']


@pytest.mark.parametrize("command", ["record", "run", "report", "delete"])
def test_a_folder_inside_the_repository_is_refused(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    mine = commands.ROOT / "tests" / "live_test" / "mine"
    assert commands.main([command, str(mine)]) == 1
    assert "is inside the repository" in capsys.readouterr().err
    assert not mine.exists()


async def test_a_wrong_key_stops_it_at_once(
    api: LiveApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api.refusals = [(1008, "API key not valid")]
    mine = folder(tmp_path / "mine", WANTED)
    assert await run(api, "run", str(mine)) == 0
    out = capsys.readouterr().out
    assert "Google opened no conversation. Is the key right" in out
    assert api.connections == 1
    assert (mine / "report.md").exists()


async def test_what_broke_off_is_held_again_by_the_same_command(
    api: LiveApi,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = RUNS[:2]
    only(monkeypatch, first, second)
    mine = folder(tmp_path / "mine", WANTED)
    api.refusals = [None, 503, 503]
    # Its only session is lost in the first conversation, and no other is had.
    model = Model(api, WANTED)
    model.loses = 1
    async with model.answering():
        await asyncio.to_thread(commands.main, ["run", str(mine)])
    out = capsys.readouterr().out
    assert f"These broke off, and the same command holds them again: {first}." in out
    # What the engine warns of is not between its lines.
    assert not [each for each in caplog.records if each.name.startswith("ai_cloud")]
    assert await run(api, "run", str(mine)) == 0
    out = capsys.readouterr().out
    assert "1 of 2 conversations are left" in out
    assert "Every conversation was held." in out


async def test_a_quota_that_runs_out_twice_in_a_row_stops_it(
    api: LiveApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api.refusals = [(1011, QUOTA)] * 2
    mine = folder(tmp_path / "mine", WANTED)
    assert await run(api, "run", str(mine)) == 0
    out = capsys.readouterr().out
    assert "Google's quota ran out twice in a row" in out
    assert api.connections == 2


@pytest.mark.parametrize(
    ("gone", "opens", "tried", "minutes", "says"),
    [
        (range(1, 4), False, 11, 3, "These broke off, and the same command holds them again: "),
        # Each was opened before it broke off, so that the network is there.
        (range(99), True, 11, 0, "These broke off, and the same command holds them again: "),
        # An hour offline is no reason to go through them all.
        (range(1, 99), False, 5, 3, "Stopped: Google opened no conversation."),
        # None was opened yet, so that the key may be wrong.
        (range(99), False, 1, 0, "Stopped: Google opened no conversation."),
    ],
)
async def test_a_network_that_is_gone_for_a_while_is_waited_for(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gone: range,
    opens: bool,
    tried: int,
    minutes: int,
    says: str,
) -> None:
    wanted = WANTED.model_copy(update={"offline": 4})
    left = runs(wanted, CONVERSATION, recorded(wanted))
    asked: list[str] = []
    waited: list[float] = []

    async def hold(run: Run, *given: Any) -> str:
        *_, log, _ = given
        log.write("begin", step=run.step, digest=run.digest)
        outcome = "failed" if len(asked) in gone else "done"
        if opens or outcome == "done":
            log.write("opened", session=1, model=run.gemini.model)
        log.write("end", outcome=outcome)
        asked.append(run.name)
        return outcome

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(commands, "hold", hold)
    monkeypatch.setattr(commands.asyncio, "sleep", sleep)
    mine = folder(tmp_path / "mine", wanted)
    (mine / "logs").mkdir()
    said = await commands._ask(mine, left, wanted, KEY, spending(CONVERSATION))
    assert said.startswith(says)
    assert (len(asked), waited.count(commands.MINUTE)) == (tried, minutes)


async def test_a_conversation_waits_until_its_tokens_fit_in_the_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clips = recorded(WANTED)
    every = {run.name: run for run in runs(WANTED, CONVERSATION, clips)}
    takes = {
        "talk-automatic-1": 1000,
        "talk-manual-1": 60_000,
        "over-manual-1": 1,
        "quota-automatic-1": 1,
    }
    waited: list[float] = []
    limited = ""

    async def hold(run: Run, *given: Any) -> str:
        *_, log, spent = given
        spent.add(Use("google", run.gemini.model, {Kind.INPUT_AUDIO: takes[run.name]}))
        log.write("begin", step=run.step, digest=run.digest)
        outcome = "limit" if run.name == limited else "done"
        log.write("end", outcome=outcome)
        return outcome

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(commands, "hold", hold)
    monkeypatch.setattr(commands.asyncio, "sleep", sleep)
    mine = folder(tmp_path / "mine", WANTED)
    (mine / "logs").mkdir()
    # The quota's has the minute for itself, however little was taken in it.
    for names in (list(takes)[:3], ["talk-automatic-1", "quota-automatic-1"]):
        left = [every[name] for name in names]
        await commands._ask(mine, left, WANTED, KEY, spending(CONVERSATION))
    assert waited == pytest.approx([0, 0, 60, 0, 60], abs=1)

    # After a quota that ran out, the next waits for a whole minute, and the one after it for none.
    waited.clear()
    limited, left = "talk-automatic-1", [every[name] for name in list(takes)[:3]]
    takes["talk-manual-1"] = 1
    said = await commands._ask(mine, left, WANTED, KEY, spending(CONVERSATION))
    assert waited == pytest.approx([0, 60, 0], abs=1)
    assert said == "These broke off, and the same command holds them again: talk-automatic-1."


async def test_it_stops_before_it_takes_more_than_it_may(
    api: LiveApi,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clips = recorded(WANTED)
    first, second = runs(WANTED, CONVERSATION, clips)[:2]
    # Room for the first as it is reckoned, and after what it took for no second.
    most = WANTED.model_copy(update={"most": float(max(first.cost, second.cost)) * 1.001})
    monkeypatch.setattr(settings, "load", lambda: (most, at(CONVERSATION, api)))
    mine = folder(tmp_path / "mine", WANTED)
    assert await run(api, "run", str(mine)) == 0
    assert f"Stopped before {second.name}" in capsys.readouterr().out
    # What was taken before counts.
    connections = api.connections
    assert await run(api, "run", str(mine)) == 0
    assert f"Stopped before {second.name}" in capsys.readouterr().out
    assert api.connections == connections


@pytest.fixture
def says(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bytes]]:
    """What the microphone hears, one recording after another."""
    heard: list[bytes] = []
    monkeypatch.setattr(commands.clips, "microphone", lambda ask: heard.pop(0))
    yield heard
    assert heard == []


SPEECH = b"".join((quiet(0.3), tone(0.2, 5000), quiet(0.2), tone(0.2, 5000), quiet(0.5)))


def test_the_clips_that_are_missing_are_recorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], says: list[bytes]
) -> None:
    mine = tmp_path / "mine"
    says += [SPEECH] * len(WANTED.clips)
    assert commands.main(["record", str(mine)]) == 0
    out = capsys.readouterr().out
    assert all(clip.say in out and clip.how in out for clip in WANTED.clips.values())
    assert f"paste your key into {mine / 'key.txt'}" in out
    assert files(mine) == {
        "clips",
        "key.txt",
        "live-test.txt",
        *(f"clips/{name}.wav" for name in WANTED.clips),
    }

    (mine / "key.txt").write_text(KEY, "utf-8")
    (mine / "clips" / "barge.wav").unlink()
    kept = (mine / "clips" / "long.wav").read_bytes()
    says += [SPEECH, SPEECH[: len(SPEECH) - 2 * 1600]]
    assert commands.main(["record", str(mine), "--again", "english"]) == 0
    out = capsys.readouterr().out
    assert [name for name in WANTED.clips if f", {name}. " in out] == ["english", "barge"]
    assert "paste your key" not in out
    assert (mine / "key.txt").read_text("utf-8") == KEY
    assert (mine / "clips" / "long.wav").read_bytes() == kept


def test_a_name_that_there_is_not_is_told(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = folder(tmp_path / "mine", WANTED)
    assert commands.main(["record", str(mine), "--again", "nothing"]) == 1
    assert "There is no nothing. There are: question, " in capsys.readouterr().err
    assert commands.main(["run", str(mine), "--again", "nothing"]) == 1
    assert "There is no nothing. There are: talk, " in capsys.readouterr().err


def test_the_clips_and_the_logs_are_deleted_and_nothing_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = folder(tmp_path / "mine", WANTED)
    (mine / "logs").mkdir()
    (mine / "logs" / "talk-automatic-1.jsonl").write_text("{}", "utf-8")
    for theirs in ("clips/photo.jpg", "clips/my song.wav", "logs/server.jsonl"):
        (mine / theirs).touch()
    # Its steps' names, and yet none that it gives.
    (mine / "logs" / "talk-automatic-old.jsonl").touch()
    (mine / "report.md").touch()
    assert commands.main(["delete", str(mine)]) == 0
    left = {"clips", "clips/photo.jpg", "clips/my song.wav", "key.txt", "live-test.txt"}
    left |= {"logs", "logs/server.jsonl", "logs/talk-automatic-old.jsonl", "report.md"}
    assert files(mine) == left
    (said,) = (line for line in capsys.readouterr().out.splitlines() if "gives no file" in line)
    assert all(name in said for name in ("photo.jpg", "my song", "server", "automatic-old"))
    assert commands.main(["delete", str(mine)]) == 0
    assert files(mine) == left


def test_a_file_that_is_open_elsewhere_is_named_and_the_others_are_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = folder(tmp_path / "mine", WANTED)
    unlink = Path.unlink

    def refused(path: Path, missing_ok: bool = False) -> None:
        if path.name == "english.wav":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", refused)
        assert commands.main(["delete", str(mine)]) == 1
    assert "has them open: english.wav." in capsys.readouterr().err
    assert files(mine) == {"clips", "clips/english.wav", "key.txt", "live-test.txt"}
    assert commands.main(["delete", str(mine)]) == 0
    assert files(mine) == {"key.txt", "live-test.txt"}


@pytest.mark.parametrize("command", ["run", "report", "delete"])
def test_a_folder_without_a_live_test_is_left_as_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    for path in (tmp_path / "clips" / "holiday.wav", tmp_path / "logs" / "server.jsonl"):
        path.parent.mkdir()
        path.touch()
    before = files(tmp_path)
    for where in (tmp_path, tmp_path / "mistyped"):
        assert commands.main([command, str(where)]) == 1
        said = capsys.readouterr()
        assert f"There is no live test in {where}. Is it the right folder?" in said.err
        assert said.out == ""
    assert files(tmp_path) == before


@pytest.mark.usefixtures("says")
@pytest.mark.parametrize("name", ["clips", "logs", "key.txt", "report.md"])
def test_a_folder_with_such_names_of_its_own_is_not_taken(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    (tmp_path / name).mkdir()
    assert commands.main(["record", str(tmp_path)]) == 1
    assert f"has {name} of its own" in capsys.readouterr().err
    assert files(tmp_path) == {name}


@pytest.mark.parametrize("name", ["clips", "logs"])
def test_nothing_is_deleted_behind_a_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    mine, other = folder(tmp_path / "mine", WANTED), tmp_path / "other"
    other.mkdir()
    (other / "song.wav").touch()
    (other / "server.jsonl").touch()
    if name == "clips":
        (mine / "clips").rename(mine / "mine")
    link(mine / name, other)
    before = files(tmp_path)
    assert commands.main(["delete", str(mine)]) == 1
    assert f"{mine / name} leads to another folder" in capsys.readouterr().err
    assert files(tmp_path) == before


def link(path: Path, to: Path) -> None:
    """A junction on Windows, where a symbolic link takes a privilege."""
    if sys.platform == "win32":
        _winapi.CreateJunction(str(to), str(path))
    else:
        path.symlink_to(to, target_is_directory=True)


def test_one_command_at_a_time_is_at_work_in_a_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], says: list[bytes]
) -> None:
    mine = folder(tmp_path / "mine", WANTED)
    with commands._alone(mine):
        for command in ("record", "run", "delete"):
            assert commands.main([command, str(mine)]) == 1
            assert "already at work" in capsys.readouterr().err
        # A report reads alone.
        assert commands.main(["report", str(mine)]) == 0
    assert commands.main(["delete", str(mine)]) == 0


def test_what_the_system_refuses_is_told_in_plain_words(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*given: object, **named: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", "report.md")

    monkeypatch.setattr(commands.report, "write", full)
    assert commands.main(["report", str(folder(tmp_path / "mine", WANTED))]) == 1
    assert capsys.readouterr().err == "No space left on device: report.md\n"


def test_a_break_off_leaves_what_is_answered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(prompt: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupted)
    assert commands.main(["run", str(folder(tmp_path / "mine", WANTED))]) == 130
    assert "The same command goes on from here." in capsys.readouterr().out


def test_what_the_cloud_logs_is_heard_again_however_a_run_ends() -> None:
    logger = logging.getLogger("ai_cloud")
    before = logger.propagate, logger.handlers[:]
    with pytest.raises(KeyboardInterrupt), commands._unlogged():
        assert not logger.propagate
        raise KeyboardInterrupt
    assert (logger.propagate, logger.handlers) == before


def only(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Have it ask ``names`` alone."""
    asks = commands.runs
    monkeypatch.setattr(
        commands, "runs", lambda *given: [run for run in asks(*given) if run.name in names]
    )

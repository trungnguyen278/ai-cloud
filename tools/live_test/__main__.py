# SPDX-License-Identifier: MIT
"""The live test's command line: ``uv run python -m tools.live_test <command> <folder>``, from the
repository's root. README.md beside this file has its steps."""

import argparse
import asyncio
import ctypes
import logging
import sys
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from ai_cloud.conversation.domain.budget import Kind, Use
from ai_cloud.conversation.service.metering import budget_of
from ai_cloud.conversation.settings import GEMINI_API_KEY_ENV, ConversationSettings
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.secrets import FILE_SUFFIX, read_optional_secret
from tools.live_test import clips, report, settings
from tools.live_test.report import is_answered
from tools.live_test.settings import LiveTestSettings
from tools.live_test.steps import Run, runs, steps
from tools.live_test.talk import MINUTE, Log, Spending, hold, read

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

ROOT = Path(__file__).resolve().parents[2]
COMMAND = "uv run python -m tools.live_test"
# The names in the owner's folder. MARK says that it is the live test's, and so are its recordings
# and logs.
CLIPS, LOGS, KEY, REPORT, MARK = "clips", "logs", "key.txt", "report.md", "live-test.txt"
_MARKED = f"""\
The live test's folder (ai-cloud, tools/live_test). This deletes the recordings and the logs in it:
{COMMAND} delete FOLDER
"""
KEYS_PAGE = "https://aistudio.google.com/apikey"
USAGE_PAGE = "https://aistudio.google.com/usage"
# How SetThreadExecutionState keeps Windows from sleeping: ES_CONTINUOUS and ES_SYSTEM_REQUIRED
# (Microsoft Learn, winbase.h, read 2026-12-31).
_CONTINUOUS, _SYSTEM_REQUIRED = 0x80000000, 0x00000001


class Missing(Exception):
    """What the live test cannot go on without, in plain words."""


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    folder: Path = args.folder.resolve()
    try:
        if folder.is_relative_to(ROOT):
            raise Missing(f"{folder} is inside the repository. Name a folder outside it.")
        wanted, conversation = settings.load()
        match args.command:
            case "record":
                _make(folder)
                with _alone(folder):
                    _record(folder, wanted, args.again)
            case "run":
                with _alone(folder):
                    _run(folder, wanted, conversation, args.again)
            case "report":
                _find(folder)
                print(f"The report is {_report(folder, wanted, conversation)}.")
            case "delete":
                with _alone(folder):
                    _delete(folder, wanted)
    except (ConfigError, Missing, clips.Unusable) as error:
        print(error, file=sys.stderr)
        return 1
    except OSError as error:
        # A drive that is not there, a disk that is full, a file that is open elsewhere.
        print(f"{error.strerror or type(error).__name__}: {error.filename}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. The same command goes on from here.")
        return 130
    return 0


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tools.live_test", description="Play recordings into Google's real model."
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    for name, says, again in (
        ("record", "record the clips that are missing", "clips to record again"),
        ("run", "hold the conversations that are missing", "steps to hold again, or all"),
        ("report", "write the report again, from the logs", None),
        ("delete", "delete the clips and the logs", None),
    ):
        command = commands.add_parser(name, help=says)
        command.add_argument("folder", type=Path, help="a folder of yours, outside the repository")
        if again is not None:
            command.add_argument("--again", nargs="+", default=[], metavar="NAME", help=again)
    return parser.parse_args(argv)


# The folder.


def _make(folder: Path) -> None:
    """Make ``folder`` the live test's, unless what it holds under the same names is not."""
    if (folder / MARK).exists():
        return
    if theirs := [name for name in (CLIPS, LOGS, KEY, REPORT) if (folder / name).exists()]:
        raise Missing(f"{folder} has {' and '.join(theirs)} of its own. Name a new folder.")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MARK).write_text(_MARKED, "utf-8", newline="\n")


def _find(folder: Path) -> None:
    if not (folder / MARK).is_file():
        raise Missing(
            f"There is no live test in {folder}. Is it the right folder? This begins one there:\n"
            f'{COMMAND} record "{folder}"'
        )


@contextmanager
def _alone(folder: Path) -> Iterator[None]:
    """Hold ``folder``: two commands at once would mix their conversations in one log, and each
    would count the cost of its own. The system lets go of it when a window is closed."""
    _find(folder)
    with (folder / MARK).open("r+b") as mark:
        try:
            if sys.platform == "win32":
                msvcrt.locking(mark.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(mark, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Missing(
                f"The live test is already at work in {folder}, in another window."
            ) from None
        try:
            yield
        finally:
            if sys.platform == "win32":
                # Closing the file does so too, but may take its time (Windows, LockFile).
                mark.seek(0)
                msvcrt.locking(mark.fileno(), msvcrt.LK_UNLCK, 1)


# record


def _record(
    folder: Path,
    wanted: LiveTestSettings,
    again: Collection[str],
    listen: Callable[[], bytes] = lambda: clips.microphone(input),
) -> None:
    _known(again, wanted.clips)
    (folder / CLIPS).mkdir(exist_ok=True)
    (folder / KEY).touch()
    missing = [
        name
        for name in wanted.clips
        if name in again or not clips.path(folder / CLIPS, name).exists()
    ]
    for number, name in enumerate(missing, 1):
        clip = wanted.clips[name]
        print(f"\n{number} of {len(missing)}, {name}. {clip.how}")
        if clip.say:
            print(f"\n    {clip.say}\n")
        taken = clips.record(name, clip, wanted.recording, wanted.silence, listen, print)
        clips.write(folder / CLIPS, taken)
        print(f"  Kept: {taken.seconds:.1f} seconds.")
    print(
        f"\nEvery clip is in {folder / CLIPS}. To record one again, by its name:\n"
        f"{_again(folder, next(iter(wanted.clips)))}"
    )
    if _key(folder) is None:
        print(f"Now paste your key into {folder / KEY}, and save it. {KEYS_PAGE} makes one.")


# run


def _run(
    folder: Path,
    wanted: LiveTestSettings,
    conversation: ConversationSettings,
    again: Collection[str],
) -> None:
    _known(again, [*steps(wanted), "all"])
    missing = _missing(folder, wanted)
    key = _key(folder)
    if key is None:
        missing.append(f"your key: paste it into {folder / KEY}. {KEYS_PAGE} makes one.")
    if missing or key is None:
        raise Missing("Nothing was asked. What is missing:\n- " + "\n- ".join(missing))
    asked = _asked(folder, wanted, conversation)
    left = [
        run for run in asked if run.step in again or "all" in again or not _is_answered(folder, run)
    ]
    spending = _spending(folder, wanted, conversation)
    if not left:
        print(f"Every question is answered. The report is {_report(folder, wanted, conversation)}.")
        return
    seconds, cost = sum(run.seconds for run in left), sum(run.cost for run in left)
    print(
        f"{len(left)} of {len(asked)} conversations are left: {_minutes(seconds)}, "
        f"{sum(run.tokens for run in left):,} tokens of input and ${cost:.2f} at Google's list "
        f"prices, of which a project without billing pays nothing. ${spending.spent:.2f} was taken "
        f"so far, and it stops at ${wanted.most:g}.\n"
        "You need not stay. Ctrl+C stops it, and the same command goes on."
    )
    input("Press Enter to start. ")
    (folder / LOGS).mkdir(exist_ok=True)
    try:
        with _awake(), _unlogged():
            ended = asyncio.run(_ask(folder, left, wanted, key, spending))
    finally:
        written = _report(folder, wanted, conversation)
    print(f"{ended} ${spending.spent:.2f} was taken in all. The report is {written}.")


async def _ask(
    folder: Path, left: Sequence[Run], wanted: LiveTestSettings, key: str, spending: Spending
) -> str:
    """Hold each of ``left``; how it went, in plain words. One that broke off is not held again
    before the others were."""
    recorded = _recorded(folder, wanted)
    broken: list[str] = []
    limited = False
    # How many conversations in a row Google opened none of.
    unopened = 0
    for number, run in enumerate(left, 1):
        if spending.spent + run.cost > spending.most:
            return f"Stopped before {run.name}, which could pass {_most(wanted)}."
        # The quota's own conversation is to pass the limit alone, with nothing before it in the
        # minute.
        limit = wanted.tokens_per_minute
        pause = spending.pause(min(run.tokens, limit), limit)
        await asyncio.sleep(MINUTE if limited else pause)
        print(f"{number} of {len(left)}: {run.name}, {_minutes(run.seconds)} ... ", end="")
        sys.stdout.flush()
        path = _log(folder, run)
        log = Log(path, key)
        try:
            outcome = await hold(run, wanted, key, recorded, log, spending)
        finally:
            log.close()
        if outcome == "bound":
            print("stopped.")
            return f"Stopped: it took {_most(wanted)}."
        if outcome == "done":
            print("done.")
        elif outcome == "limit":
            print("Google closed it: your key's quota ran out.")
            if limited:
                return (
                    "Stopped: Google's quota ran out twice in a row. Run the same command again "
                    f"tomorrow. {USAGE_PAGE} shows what is left."
                )
        else:
            print("broken off.")
        opened = any(entry["event"] == "opened" for entry in read(path)[-1])
        unopened = 0 if opened or outcome != "failed" else unopened + 1
        if unopened:
            # Once one was opened, the key is right, and the network can come back.
            if unopened in (number, wanted.offline):
                return (
                    "Stopped: Google opened no conversation. Is the key right, and this PC "
                    f"online? The end of {path} has what Google said."
                )
            await asyncio.sleep(MINUTE)
        if not is_answered(read(path)[-1], run.digest):
            broken.append(run.name)
        limited = outcome == "limit"
    if broken:
        return f"These broke off, and the same command holds them again: {', '.join(broken)}."
    return "Every conversation was held."


def _minutes(seconds: float) -> str:
    return f"about {max(1, round(seconds / 60))} min"


def _most(wanted: LiveTestSettings) -> str:
    return f"${wanted.most:g} (most, in {settings.FILE})"


@contextmanager
def _unlogged() -> Iterator[None]:
    """Print nothing that the engine logs: it warns of each session that it lost, which some
    conversations are for."""
    logger, nowhere = logging.getLogger("ai_cloud"), logging.NullHandler()
    propagates = logger.propagate
    logger.addHandler(nowhere)
    logger.propagate = False
    try:
        yield
    finally:
        logger.propagate = propagates
        logger.removeHandler(nowhere)


@contextmanager
def _awake() -> Iterator[None]:
    """Keep Windows from going to sleep for want of a key pressed."""
    if sys.platform != "win32":
        yield
        return
    state = ctypes.windll.kernel32.SetThreadExecutionState
    state(_CONTINUOUS | _SYSTEM_REQUIRED)
    try:
        yield
    finally:
        state(_CONTINUOUS)


# report


def _report(folder: Path, wanted: LiveTestSettings, conversation: ConversationSettings) -> Path:
    if missing := _missing(folder, wanted):
        raise Missing("There is nothing to report on. What is missing:\n- " + "\n- ".join(missing))
    digests = {run.name: run.digest for run in _asked(folder, wanted, conversation)}
    written = report.write(
        (folder / LOGS).glob("*.jsonl"), digests, wanted, budget_of(conversation)
    )
    (folder / REPORT).write_text(written, "utf-8", newline="\n")
    return folder / REPORT


# delete


def _delete(folder: Path, wanted: LiveTestSettings) -> None:
    """Only what this wrote, by the names that it gives, in the folder that it marked as its own."""
    for path in (folder / CLIPS, folder / LOGS):
        if path.is_symlink() or path.is_junction():
            raise Missing(f"{path} leads to another folder, so nothing was deleted.")
    recordings = [clips.path(folder / CLIPS, name) for name in wanted.clips]
    logs = [
        path
        for name, step in steps(wanted).items()
        for variant in step.variants
        for path in (folder / LOGS).glob(f"{name}-{variant}-*.jsonl")
        if path.stem.removeprefix(f"{name}-{variant}-").isdecimal()
    ]
    gone, kept = 0, []
    for path in (*recordings, *logs):
        if not path.exists():
            continue
        try:
            path.unlink()
            gone += 1
        except PermissionError:
            kept.append(path.name)
    for name in (CLIPS, LOGS):
        if (folder / name).is_dir() and not any((folder / name).iterdir()):
            (folder / name).rmdir()
    print(f"Deleted {gone} files: the recordings, and the logs of what was said.")
    if kept:
        raise Missing(
            f"Still there, for another program has them open: {', '.join(kept)}. Close it, and run "
            "the same command again."
        )
    others = [path.name for name in (CLIPS, LOGS) for path in (folder / name).glob("*")]
    if others:
        print(f"Left, for the live test gives no file such a name: {', '.join(others)}.")
    print(f"Left in {folder}: your key, and the report if there is one, which holds figures alone.")


# What they share.


def _key(folder: Path) -> str | None:
    """The key, read as the agent reads its own."""
    if not (folder / KEY).exists():
        return None
    key = read_optional_secret(
        GEMINI_API_KEY_ENV, {GEMINI_API_KEY_ENV + FILE_SUFFIX: str(folder / KEY)}
    )
    return (key and key.strip()) or None


def _missing(folder: Path, wanted: LiveTestSettings) -> list[str]:
    absent = [name for name in wanted.clips if not clips.path(folder / CLIPS, name).exists()]
    how = f'{COMMAND} record "{folder}"'
    return [f"the clips {', '.join(absent)}, which this records: {how}"] if absent else []


def _again(folder: Path, name: str) -> str:
    """The command that records the clip ``name`` again."""
    return f'{COMMAND} record "{folder}" --again {name}'


def _asked(folder: Path, wanted: LiveTestSettings, conversation: ConversationSettings) -> list[Run]:
    return runs(wanted, conversation, _recorded(folder, wanted))


def _recorded(folder: Path, wanted: LiveTestSettings) -> dict[str, clips.Clip]:
    recorded = {}
    for name in wanted.clips:
        try:
            recorded[name] = clips.read(folder / CLIPS, name, wanted.recording)
        except clips.Unusable as error:
            raise Missing(f"{error} This records it again:\n{_again(folder, name)}") from None
    return recorded


def _log(folder: Path, run: Run) -> Path:
    return folder / LOGS / f"{run.name}.jsonl"


def _is_answered(folder: Path, run: Run) -> bool:
    path = _log(folder, run)
    held = read(path) if path.exists() else []
    return any(is_answered(entries, run.digest) for entries in held)


def _spending(
    folder: Path, wanted: LiveTestSettings, conversation: ConversationSettings
) -> Spending:
    """What every conversation in the folder took, those that broke off too."""
    budget, most = budget_of(conversation), Decimal(str(wanted.most))
    before = Spending(budget, Decimal(0), most)
    for path in (folder / LOGS).glob("*.jsonl"):
        for entries in read(path):
            for each in entries:
                if each["event"] == "used":
                    units = {Kind(kind): count for kind, count in each["units"].items()}
                    before.add(Use("google", each["model"], units))
    return Spending(budget, before.spent, most)


def _known(names: Collection[str], known: Collection[str]) -> None:
    if unknown := [name for name in names if name not in known]:
        raise Missing(f"There is no {', '.join(unknown)}. There are: {', '.join(known)}.")


if __name__ == "__main__":
    sys.exit(main())

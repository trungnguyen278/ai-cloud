# SPDX-License-Identifier: MIT
"""A model that answers the live test's clips over the double of Gemini Live, and the clips: tones,
each as loud as its place in the settings, by which the model knows it."""

import asyncio
import contextlib
import time
from array import array
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from pathlib import Path

from gemini import (
    LiveApi,
    Session,
    activity,
    called,
    content,
    ended,
    ended_waiting,
    leaves,
    resumes,
    said,
    used,
    voice,
    wrote,
)
from websockets.exceptions import ConnectionClosed

from ai_cloud.conversation.adapters.gemini import VOICE_RATE
from ai_cloud.conversation.service.metering import budget_of
from ai_cloud.conversation.settings import ConversationSettings
from tools.live_test import clips, settings
from tools.live_test.settings import LiveTestSettings
from tools.live_test.talk import Spending

RATE = 16_000
KEY = "a-key-of-the-tests"
# What the model says and writes down, which no report may hold.
ANSWER = "Ánh sáng, Paris, bướm, Mướp, bốn"
HEARD = "vì sao bầu trời"
HANDLE = "handle-of-a-session"
QUOTA = "You exceeded your current quota, please check your plan"
# What each of its turns took.
COUNT = {
    "promptTokenCount": 300,
    "promptTokensDetails": {"AUDIO": 100, "TEXT": 200},
    "responseTokenCount": 40,
    "responseTokensDetails": {"AUDIO": 40},
}
_FIRST, _APART = 4000, 1000


def small(repeats: int = 1) -> tuple[LiveTestSettings, ConversationSettings]:
    """The settings as shipped, but for how long everything takes."""
    wanted, conversation = settings.load()
    changes = {
        "repeats": repeats,
        "rest": 0.1,
        "patience": 0.6,
        "into": 0.05,
        "count_timeout": 0.3,
        "hour": 3,
        "quota": wanted.quota.model_copy(update={"questions": 4}),
        "recording": wanted.recording.model_copy(update={"apart": 0.05, "margin": 0.06}),
        "clips": {
            name: clip.model_copy(update={"pause": 0.15 if clip.pause else 0})
            for name, clip in wanted.clips.items()
        },
    }
    return wanted.model_copy(update=changes), conversation


def at(conversation: ConversationSettings, api: LiveApi) -> ConversationSettings:
    """``conversation``, with its model at ``api``."""
    gemini = conversation.gemini.model_copy(update={"url": api.url, "retry_delay": 0.01})
    return conversation.model_copy(update={"gemini": gemini})


def tone(seconds: float, level: int) -> bytes:
    return array("h", [level, -level] * round(seconds * RATE / 2)).tobytes()


def quiet(seconds: float) -> bytes:
    return bytes(2 * round(seconds * RATE))


def recorded(wanted: LiveTestSettings) -> dict[str, clips.Clip]:
    """A clip of each, a third of a second long, the one with a pause with one."""
    return {name: _recorded(number, name, wanted) for number, name in enumerate(wanted.clips)}


def _recorded(number: int, name: str, wanted: LiveTestSettings) -> clips.Clip:
    level = _FIRST + number * _APART
    middle = quiet(0.6) if wanted.clips[name].pause else tone(0.1, level)
    pcm = b"".join((quiet(0.3), tone(0.1, level), middle, tone(0.1, level), quiet(0.5)))
    return clips.record(
        name, wanted.clips[name], wanted.recording, wanted.silence, lambda: pcm, print
    )


def folder(path: Path, wanted: LiveTestSettings, key: str = KEY) -> Path:
    """The owner's folder at ``path``, with its clips and its key."""
    (path / "clips").mkdir(parents=True)
    (path / "live-test.txt").write_text("The live test's.", "utf-8")
    for clip in recorded(wanted).values():
        clips.write(path / "clips", clip)
    (path / "key.txt").write_text(f"{key}\n", "utf-8")
    return path


def spending(conversation: ConversationSettings, spent: float = 0, most: float = 3) -> Spending:
    return Spending(budget_of(conversation), Decimal(spent), Decimal(most))


class Model:
    """What answers the sessions of ``api``, one for each kind of the shipped models."""

    def __init__(self, api: LiveApi, wanted: LiveTestSettings) -> None:
        self._api = api
        self._names = list(wanted.clips)
        self._sessions: set[asyncio.Task[None]] = set()
        # The clips whose ends it heard, a pause's twice.
        self.heard: list[str] = []
        # Whether it closes a session of the quota's step at its third question.
        self.limited = True
        # How many sessions it breaks off at their first question.
        self.loses = 0
        # How many seconds after a speech it answers.
        self.thinks = 0.1
        # What Google may do that nobody hopes for: give a session its handle only once it heard
        # so many questions; say nothing at all of what is not for it; go on with an answer that
        # it is told to stop, or end it so many seconds late; and have the transcriber end its
        # turns, and tell what it takes at each of so many seconds.
        self.handle_after = 0
        self.mute = False
        self.obeys = True
        self.late = 0.0
        self.tells: float | None = None

    @contextlib.asynccontextmanager
    async def answering(self) -> AsyncIterator[None]:
        lines = [
            asyncio.create_task(self._line("gemini-4-live", self._converse)),
            asyncio.create_task(self._line("gemini-transcribe-live-1", self._write)),
        ]
        try:
            yield
        finally:
            for task in (*lines, *self._sessions):
                task.cancel()
            await asyncio.gather(*lines, *self._sessions, return_exceptions=True)

    async def _line(self, model: str, talk: Callable[[Session], Awaitable[None]]) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                session = await self._api.session(model)
                self._sessions.add(asyncio.create_task(self._hold(session, talk)))

    async def _hold(self, session: Session, talk: Callable[[Session], Awaitable[None]]) -> None:
        with contextlib.suppress(ConnectionClosed):
            await talk(session)

    async def _write(self, session: Session) -> None:
        """What the transcriber does: it writes down what it hears."""
        telling = asyncio.create_task(self._tell(session))
        try:
            async for sign, _ in _speech(session):
                if sign == "START":
                    await session.say(content(interimInputTranscription={"text": HEARD}))
                elif sign == "END":
                    await session.say(wrote(HEARD))
                    if self.tells is not None:
                        await session.say(content(generationComplete=True), ended())
        finally:
            telling.cancel()

    async def _tell(self, session: Session) -> None:
        with contextlib.suppress(ConnectionClosed):
            while self.tells is not None:
                await asyncio.sleep(self.tells)
                await session.say(used(**COUNT))

    async def _converse(self, session: Session) -> None:
        if len(self.heard) >= self.handle_after:
            await session.say(resumes(HANDLE))
        automatic = "automaticActivityDetection" not in str(session.setup) or (
            "'disabled': True" not in str(session.setup)
        )
        full = len(str(session.setup)) > 50_000
        answers = Answers(session, mute=self.mute, thinks=self.thinks)
        told = asyncio.create_task(self._told(session, answers))
        waited, questions = False, 0
        try:
            async for sign, level in _speech(session):
                if sign == "NOTHING":
                    await session.say(leaves(0.5))
                    continue
                if sign == "START":
                    await answers.stop(interrupted=True)
                    answers.hears = True
                    if automatic:
                        await session.say(activity("START"))
                    continue
                answers.hears = False
                name = self._names[(level - _FIRST) // _APART]
                self.heard.append(name)
                if len(self.heard) == self.handle_after:
                    await session.say(resumes(HANDLE))
                if automatic:
                    await session.say(activity("END"), wrote(HEARD))
                questions += 1
                if self.loses:
                    self.loses -= 1
                    return session.break_off()
                if full and self.limited and questions == 3:
                    await session.close(1011, QUOTA)
                if name == "pause" and not waited:
                    waited = True
                    await session.say(ended_waiting())
                    continue
                waited = False
                answers.begin(name)
        finally:
            told.cancel()

    async def _told(self, session: Session, answers: Answers) -> None:
        """An empty client content stops the model, and one with words asks it."""
        while True:
            with contextlib.suppress(TimeoutError):
                asked = (await session.told()).get("clientContent")
                if asked is None:
                    continue
                if not asked.get("turns"):
                    if self.obeys:
                        await answers.stop(interrupted=False, late=self.late)
                elif asked.get("turnComplete"):
                    answers.begin("question")


class Answers:
    """What a session says, one answer at a time."""

    def __init__(self, session: Session, *, mute: bool, thinks: float) -> None:
        self._session = session
        self._mute = mute
        self._thinks = thinks
        self._task: asyncio.Task[None] | None = None
        # Whether a speech is under way.
        self.hears = False

    def begin(self, name: str) -> None:
        self._task = asyncio.create_task(self._answer(name))

    async def stop(self, *, interrupted: bool, late: float = 0) -> None:
        """Break off the answer under way, or the turn of the speech that is."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
        elif not self.hears:
            return
        await asyncio.sleep(late)
        signs = [content(interrupted=True)] if interrupted else []
        await self._session.say(*signs, used(ended(), **COUNT))

    async def _answer(self, name: str) -> None:
        await asyncio.sleep(self._thinks)
        with contextlib.suppress(ConnectionClosed):
            if name in ("aside", "television"):
                if self._mute:
                    return None
                return await self._session.say(used(ended(), **COUNT))
            if name == "goodbye":
                await self._session.say(called("end_conversation"))
            # As long as the turn lasts, though it is sent at once.
            sound = tone(VOICE_RATE / RATE if name == "long" else 0.02, 100)
            await self._session.say(voice(sound), said(ANSWER))
            await asyncio.sleep(1 if name == "long" else 0.02)
            await self._session.say(content(generationComplete=True), used(ended(), **COUNT))


async def _speech(session: Session) -> AsyncIterator[tuple[str, int]]:
    """Where a speech starts and ends in what ``session`` hears, and how loud it is; or that it
    heard NOTHING for a while from its beginning. It goes by the sound's own time, so that a test
    on a busy machine cuts no speech; only the manual mode gives none after a speech."""
    read, silent, level = 0, 0, 0
    last, speaking, told = time.monotonic(), False, False
    while not session.closed.is_set():
        await asyncio.sleep(0.005)
        # Whole stretches of 10 ms, but for the last of a speech in the manual mode.
        while len(new := session.sound[read : read + 320]) == 320:
            read, last = read + 320, time.monotonic()
            if loud := max(array("h", new)):
                silent, level, told = 0, loud, True
                if not speaking:
                    speaking = True
                    yield "START", level
            elif speaking and (silent := silent + 1) == 10:
                speaking = False
                yield "END", level
            elif not told and read >= 1.2 * 2 * RATE:
                told = True
                yield "NOTHING", 0
        if speaking and time.monotonic() - last >= 0.3:
            speaking = False
            yield "END", level

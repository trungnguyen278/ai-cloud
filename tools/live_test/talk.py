# SPDX-License-Identifier: MIT
"""One conversation of the live test: the clips, played into the cloud's own engine at their real
pace, and a log of what came and when.

The log holds what the clips and the model say, so it stays with the clips, outside the
repository. It never holds the key, nor a handle, which resumes what was said (PRIV-5, SEC-5)."""

import asyncio
import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from google.genai import types
from google.genai.errors import APIError
from google.genai.live import AsyncLive, AsyncSession
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ai_cloud.conversation.adapters.gemini import (
    HEARING_RATE,
    VOICE_RATE,
    GeminiEngine,
    GeminiFailed,
)
from ai_cloud.conversation.domain.budget import Budget, Kind, Use
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import (
    Finished,
    Goodbye,
    Heard,
    LimitReached,
    Said,
    SpeechEnded,
    SpeechStarted,
    Voice,
    Waits,
)
from tools.live_test.clips import Clip
from tools.live_test.settings import LiveTestSettings
from tools.live_test.steps import Act, Run

_SAMPLE = 2
# Over which Google counts its limits (Rate limits, read 2026-12-31).
MINUTE = 60.0


class Broken(Exception):
    """The conversation cannot go on: ``failed``, ``limit``, ``bound``, or ``stuck`` where
    a clip never comes to its end."""


class Log:
    """A line of JSON for each thing that happens, with its seconds since the log was opened. A
    conversation that is held again goes on in the file of the one before."""

    def __init__(self, path: Path, key: str) -> None:
        # A line that was broken off is not to swallow the next.
        after = path.exists() and path.stat().st_size > 0
        self._file = path.open("a", encoding="utf-8", newline="\n")
        self._file.write("\n" if after else "")
        self._key = key
        self._began = time.monotonic()

    def write(self, event: str, **fields: Any) -> None:
        at = round(time.monotonic() - self._began, 3)
        line = json.dumps({"at": at, "event": event, **fields}, ensure_ascii=False)
        self._file.write(line.replace(self._key, "<the key>") + "\n")
        self._file.flush()

    def close(self) -> None:
        self._file.close()


def read(path: Path) -> list[list[dict[str, Any]]]:
    """What the log at ``path`` has of each conversation that was held, the last of them last."""
    held: list[list[dict[str, Any]]] = []
    # Cut off in the middle of a letter, it is still read up to there.
    for line in path.read_text("utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            # Broken off, or empty.
            continue
        if entry["event"] == "begin":
            held.append([])
        if held:
            held[-1].append(entry)
    return held


class Spending:
    """What the live test took so far, in US dollars, and the most that it may."""

    def __init__(self, budget: Budget, spent: Decimal, most: Decimal) -> None:
        self.spent, self.most = spent, most
        self._budget = budget
        # The tokens of input, each with when it was told.
        self._given: list[tuple[float, int]] = []

    def add(self, use: Use) -> None:
        prices = self._budget.prices[use.model]
        self.spent += sum(prices.cost(kind, units) for kind, units in use.units.items())
        given = sum(units for kind, units in use.units.items() if kind.startswith("input"))
        self._given.append((time.monotonic(), given))

    @property
    def over(self) -> bool:
        return self.spent > self.most

    def pause(self, tokens: int, limit: int) -> float:
        """Seconds until ``tokens`` more fit in ``limit`` a minute."""
        now, given = time.monotonic(), tokens
        for at, each in reversed(self._given):
            given += each
            if now - at >= MINUTE:
                break
            if given > limit:
                return MINUTE - (now - at)
        return 0.0


class Tap:
    """The engine's sessions with Google, as they pass: it logs each message as it comes."""

    def __init__(self, log: Log, model: str, *, handles: bool) -> None:
        self._log = log
        # The one that converses; any other writes down what the person says.
        self._model = model
        self._handles = handles
        self.opened: list[str] = []
        # The newest session with the model that converses, for lose().
        self._session: AsyncSession | None = None
        # The one that lose() ended.
        self.gone: AsyncSession | None = None
        # When something of the conversation came last; until when the voice of a turn that has not
        # ended plays; and whether Google closes the session.
        self.last = self.plays_until = 0.0
        self.leaving = False

    @contextmanager
    def on(self) -> Iterator[None]:
        connect = AsyncLive.connect
        tap = self

        @asynccontextmanager
        async def tapped(
            live: AsyncLive, *, model: str, config: types.LiveConnectConfig
        ) -> AsyncIterator[Any]:
            resumption = config.session_resumption
            tap._log.write(
                "opening",
                model=model,
                resumes=bool(resumption and resumption.handle),
                told=config.history_config is not None,
            )
            began = len(tap.opened)
            try:
                async with connect(live, model=model, config=config) as session:
                    tap.opened.append(model)
                    tap._log.write("opened", session=len(tap.opened), model=model)
                    if resumption is not None:
                        tap._session = session
                    yield _Tapped(tap, session, len(tap.opened))
            except Exception as error:
                if len(tap.opened) == began:
                    tap._log.write("refused", model=model, **_why(error))
                raise

        AsyncLive.connect = tapped  # type: ignore[method-assign]
        try:
            yield
        finally:
            AsyncLive.connect = connect  # type: ignore[method-assign]

    async def lose(self) -> None:
        """End the newest session, as if its connection were lost: what Google still says until it
        closes too, a round trip later, never comes."""
        assert self._session is not None
        self.gone = self._session
        await self._session.close()

    def came(self, session: int, message: types.LiveServerMessage) -> None:
        entry, model = _entry(message), self.opened[session - 1]
        self._log.write("message", session=session, model=model, **entry)
        if message.go_away is not None:
            self.leaving = True
        # A handle and a count come at any time, and the transcriber ends turns of its own: none
        # of them says that the conversation goes on.
        if model != self._model:
            says = bool(entry.get("heard") or entry.get("interim"))
        else:
            says = bool(entry.keys() - {"handle", "usage"})
            self.plays(entry.get("voice", 0))
            if entry.keys() & {"ended", "interrupted"}:
                self.plays_until = 0.0
        if says:
            self.last = time.monotonic()
        if not self._handles:
            message.session_resumption_update = None

    def plays(self, voice: int) -> None:
        """``voice`` more bytes are to be played, after those that came before."""
        if voice:
            seconds = voice / (VOICE_RATE * _SAMPLE)
            self.plays_until = max(time.monotonic(), self.plays_until) + seconds

    def lost(self, session: int, error: Exception) -> None:
        self._log.write("lost", session=session, **_why(error))

    def sent(self, session: int, turns: Any) -> None:
        self._log.write("sent", session=session, what="told" if turns else "stop")


class _Tapped:
    """A session, whose messages the tap sees before the engine does."""

    def __init__(self, tap: Tap, session: AsyncSession, number: int) -> None:
        self._tap = tap
        self._session = session
        self._number = number

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def receive(self) -> AsyncIterator[types.LiveServerMessage]:
        try:
            async for message in self._session.receive():
                if self._tap.gone is self._session:
                    continue
                self._tap.came(self._number, message)
                yield message
        except Exception as error:
            self._tap.lost(self._number, error)
            raise

    async def send_client_content(self, **said: Any) -> None:
        self._tap.sent(self._number, said.get("turns"))
        await self._session.send_client_content(**said)


def _entry(message: types.LiveServerMessage) -> dict[str, Any]:
    """What ``message`` says, with its sound as a number of bytes, and its handle as there."""
    said: dict[str, Any] = {}
    if message.voice_activity is not None and message.voice_activity.voice_activity_type:
        said["activity"] = message.voice_activity.voice_activity_type.value
    if message.tool_call is not None:
        said["calls"] = [call.name for call in message.tool_call.function_calls or []]
    if message.session_resumption_update is not None:
        said["handle"] = bool(message.session_resumption_update.new_handle)
    if message.go_away is not None:
        said["leaves_in"] = message.go_away.time_left
    if (usage := message.usage_metadata) is not None:
        said["usage"] = usage.model_dump(mode="json", exclude_none=True)
    if (content := message.server_content) is None:
        return said
    if content.model_turn is not None:
        blobs = [part.inline_data for part in content.model_turn.parts or [] if part.inline_data]
        said["voice"] = sum(len(blob.data or b"") for blob in blobs)
    for name, words in (
        ("heard", content.input_transcription),
        ("interim", content.interim_input_transcription),
        ("said", content.output_transcription),
    ):
        if words is not None:
            said[name] = words.text or ""
    for name, sign in (
        ("interrupted", content.interrupted),
        ("generated", content.generation_complete),
        ("ended", content.turn_complete),
        ("waits", content.waiting_for_input),
    ):
        if sign:
            said[name] = True
    if content.interaction_status is not None:
        said["status"] = content.interaction_status.value
    if content.turn_complete_reason is not None:
        said["reason"] = content.turn_complete_reason.value
    return said


def _why(error: Exception) -> dict[str, Any]:
    """How a session was closed or refused: its code, and Google's words, for this log alone."""
    match error:
        case APIError():
            return {"code": error.code, "words": str(error.details)}
        case ConnectionClosed() if error.rcvd is not None:
            return {"code": error.rcvd.code, "words": error.rcvd.reason}
        case InvalidStatus():
            body = (error.response.body or b"").decode(errors="replace")
            return {"code": error.response.status_code, "words": body}
    return {"code": None, "words": type(error).__name__}


async def hold(
    run: Run,
    settings: LiveTestSettings,
    key: str,
    clips: Mapping[str, Clip],
    log: Log,
    spending: Spending,
) -> str:
    """Hold ``run``'s conversation; how it ended: ``done``, or as Broken says."""
    log.write(
        "begin",
        date=datetime.now(UTC).isoformat(timespec="seconds"),
        step=run.step,
        variant=run.variant,
        round=run.round,
        digest=run.digest,
        model=run.gemini.model,
        transcriber=run.gemini.transcriber,
        detection=run.gemini.detection,
        silence=run.gemini.silence,
    )

    def used(use: Use) -> None:
        log.write("used", model=use.model, units=_some(use.units), estimated=use.estimated)
        spending.add(use)

    tap = Tap(log, run.gemini.model, handles=run.handles)
    with tap.on():
        engine = GeminiEngine(run.gemini, key, _conversation(settings), used)
        talk = Talk(settings, engine, tap, log, clips, spending)
        models = {run.gemini.model}
        if run.gemini.detection == "manual":
            models.add(run.gemini.transcriber)
        outcome = await talk.hold(run.acts, models)
    log.write("end", outcome=outcome)
    return outcome


def _some(units: Mapping[Kind, int]) -> dict[str, int]:
    return {kind.value: tokens for kind, tokens in units.items() if tokens}


def _conversation(settings: LiveTestSettings) -> Conversation:
    now = datetime.now(UTC)
    return Conversation(
        id=uuid.uuid4(),
        home_id=uuid.uuid4(),
        device_id=uuid.uuid4(),
        registered=now,
        trigger="wake_word",
        battery=None,
        charging=None,
        time_zone=settings.time_zone,
        languages=tuple(settings.languages),
        create_time=now,
    )


class Talk:
    """Who speaks to the engine: it plays the clips, and silence between them."""

    def __init__(
        self,
        settings: LiveTestSettings,
        engine: GeminiEngine,
        tap: Tap,
        log: Log,
        clips: Mapping[str, Clip],
        spending: Spending,
    ) -> None:
        self._settings = settings
        self._engine = engine
        self._tap = tap
        self._log = log
        self._clips = clips
        self._spending = spending
        self._broken: str | None = None
        # The clip that is played, what is left of it, when its first piece was, and when its
        # speech is over.
        self._left: memoryview | None = None
        self._clip: Clip | None = None
        self._began = self._over_at = 0.0
        # When the clip is given up, and when the model last ended a turn, or waited.
        self._by = math.inf
        self._verdict = 0.0
        # Of the clip that is played: when an answer began, the words that were written down,
        # and whether the person speaks.
        self._answered: float | None = None
        self._words = False
        self._speaking = False

    async def hold(self, acts: Sequence[Act], models: set[str]) -> str:
        listening = asyncio.create_task(self._listen())
        playing = asyncio.create_task(self._play())
        try:
            await self._until(lambda: models <= set(self._tap.opened))
            for act in acts:
                await self._do(act)
        except Broken as broken:
            return str(broken)
        finally:
            self._log.write("did", what="close")
            playing.cancel()
            await self._engine.aclose()
            await asyncio.gather(listening, playing, return_exceptions=True)
        return "done"

    async def _do(self, act: Act) -> None:
        now = time.monotonic()
        self._answered, self._words, self._speaking = None, False, False
        if act.clip is None:
            self._over_at, self._by = now, math.inf
        else:
            clip = self._clips[act.clip]
            self._clip, self._left, self._began = clip, memoryview(clip.pcm), now
            self._over_at = now + clip.ends
            self._by = now + clip.seconds + self._settings.long_answer + self._settings.patience
            self._log.write("clip", clip=act.clip, begins=clip.begins, ends=clip.ends, gap=clip.gap)
        ready = self._ready(act)
        if ready is None:
            await self._until(self._over)
            return
        if act.until == "leaving":
            await self._until(ready, longest=self._settings.hour)
        else:
            await self._until(lambda: ready() or self._over())
        reached = ready()
        self._log.write("reached", what=act.until, reached=reached)
        if not reached:
            return
        if act.then == "stop":
            self._log.write("did", what="stop")
            await self._engine.interrupt(0)
            # The count may come late, and a model that does not stop goes on for long: the next
            # clip then cuts into it, and the log says so.
            self._by = math.inf
            quiet = await self._until(
                lambda: self._quiet(self._settings.count_timeout),
                longest=self._settings.long_answer,
            )
            self._log.write("reached", what="quiet", reached=quiet)
        elif act.then == "lose":
            opened = len(self._tap.opened)
            self._log.write("did", what="lose")
            await self._tap.lose()
            await self._until(
                lambda: len(self._tap.opened) > opened, longest=self._settings.patience
            )
            # What the engine says of the session that it lost is no verdict on the clip.
            self._verdict, self._over_at = 0.0, max(self._over_at, time.monotonic())
            await self._until(self._over)

    def _ready(self, act: Act) -> Callable[[], bool] | None:
        match act.until:
            case "answer":
                into = self._settings.into
                return lambda: (
                    self._answered is not None
                    and self._verdict < self._answered
                    and time.monotonic() - self._answered >= into
                )
            case "middle":
                assert self._clip is not None
                middle = self._began + self._clip.middle
                return lambda: time.monotonic() >= middle
            case "judging":
                return lambda: (
                    self._words
                    and self._answered is None
                    and not self._speaking
                    and time.monotonic() >= self._over_at
                )
            case "leaving":
                return lambda: self._tap.leaving
        return None

    def _over(self) -> bool:
        """Whether the model has said what it has to say of the clip."""
        if self._verdict > self._over_at and not self._speaking:
            return self._quiet(self._settings.rest)
        return self._quiet(self._settings.patience)

    def _quiet(self, seconds: float) -> bool:
        """Whether nothing came for ``seconds``. A model that spoke ends its turn once its voice
        was played, though it sent it sooner."""
        last = max(self._tap.last, self._over_at, self._tap.plays_until)
        return time.monotonic() - last >= seconds

    async def _until(self, done: Callable[[], bool], longest: float = math.inf) -> bool:
        """Wait until ``done``, or ``longest`` seconds; whether it is."""
        by = time.monotonic() + longest
        while True:
            if self._spending.over:
                raise Broken("bound")
            if self._broken is not None:
                raise Broken(self._broken)
            if done():
                return True
            if (now := time.monotonic()) >= by:
                return False
            if now >= self._by:
                raise Broken("stuck")
            await asyncio.sleep(self._settings.piece)

    async def _play(self) -> None:
        """Give the engine the clip, or silence, a piece at a time, as fast as it lasts."""
        piece = round(self._settings.piece * HEARING_RATE) * _SAMPLE
        silence = bytes(piece)
        due = time.monotonic()
        while True:
            pcm = silence
            if self._left is not None:
                pcm = bytes(self._left[:piece]).ljust(piece, b"\0")
                self._left = self._left[piece:] or None
            await self._engine.hear(pcm)
            due += self._settings.piece
            await asyncio.sleep(max(0.0, due - time.monotonic()))

    async def _listen(self) -> None:
        try:
            async for event in self._engine.events():
                self._heard(event)
        except GeminiFailed as error:
            # It names the error, its code and its place, and nothing that it says.
            self._log.write("failed", what=str(error))
            self._broken = "failed"

    def _heard(self, event: object) -> None:
        now = time.monotonic()
        match event:
            case Voice():
                if self._answered is None and now >= self._over_at:
                    self._answered = now
                return
            case Said():
                return
            case Heard():
                self._words = self._words or bool(event.text.strip())
                return
            case SpeechStarted():
                self._speaking = True
            case SpeechEnded():
                self._speaking = False
            case Finished() | Waits() | Goodbye():
                self._verdict = now
            case LimitReached():
                self._broken = "limit"
        self._log.write("engine", what=type(event).__name__)

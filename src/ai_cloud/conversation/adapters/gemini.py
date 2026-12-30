# SPDX-License-Identifier: MIT
"""The Gemini engine: a Gemini Live model hears a conversation, judges what is meant for it, and
answers (docs/decisions/0017-voice-models.md, docs/decisions/0033-the-cloud-s-own-engine-over-
gemini-live.md), over the Live API (Google's API reference, Live API; its guides, Capabilities and
Session management, read 2026-12-30), by Google's SDK.

One detector finds where each speech begins and ends, by ``detection`` (ADR-0017, decision 2):

- **automatic:** the model's own, which says so in ``voiceActivity``;
- **manual:** Gemini Transcribe Live, which hears everything. The model then hears each speech
  alone, between an ``activityStart`` and an ``activityEnd``.

A conversation outlives its model's sessions: Google closes each within about an hour, and a
connection can be lost. The next resumes it by the handle that Google gave last or, when that
fails, is told what was said. What the person says meanwhile waits for it, and what they said that
the lost one had not judged yet, the next is asked.

Each model tells what it took in its ``usageMetadata``, which goes on as it is told. A turn
of the model that ends with no such count is estimated instead, once the engine did what it can to
have one: it stops the turn under way as the conversation ends
(docs/decisions/0034-metering-and-the-daily-budget.md, decision 1).

Nothing that anyone said reaches an exception's text or a log (PRIV-5), nor does a handle, which
resumes what was said: what Google's SDK raises may hold a message whole.
"""

import asyncio
import logging
import math
import random
import traceback
from abc import ABC, abstractmethod
from collections import Counter, deque
from collections.abc import AsyncGenerator, Coroutine, Mapping, Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from google import genai
from google.genai import errors, types
from google.genai.live import AsyncSession
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from ai_cloud.conversation.domain.budget import Kind, Use
from ai_cloud.conversation.domain.model import Conversation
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
    forget_output,
)
from ai_cloud.conversation.ports import Used
from ai_cloud.conversation.settings import GeminiSettings

# Who the models are of, as what they take is told.
PROVIDER = "google"

# Samples a second that the Live API hears, and that it speaks (Capabilities, Audio formats).
HEARING_RATE = 16_000
VOICE_RATE = 24_000
_SAMPLE = 2
_AUDIO = f"audio/pcm;rate={HEARING_RATE}"
# Tokens that Google counts for a second of sound (Best practices, Pricing and billing, read
# 2026-12-30).
_TOKENS_A_SECOND = 25

# The tool by which the model ends the conversation: the person's goodbye, which it understands
# in whichever words and language they say it.
_END = types.FunctionDeclaration(
    name="end_conversation",
    description=(
        "Ends this conversation at once, without a word. Call it, in place of any answer, when "
        "the person says goodbye, or that they are done or need nothing more."
    ),
    # The model waits for its result, and does not speak over it.
    behavior=types.Behavior.BLOCKING,
)
# How Google tells that a quota ran out: HTTP's Too Many Requests (RFC 6585) at the handshake, and
# past it a close as an internal error (RFC 6455, 7.4.1), which it closes a session for its own
# faults with too: only the reason tells them apart. Its reference has the code and the status,
# RESOURCE_EXHAUSTED (Live API, WebSocket close codes, read 2026-12-30), and its developers' forum
# what comes: "Resource has been exhausted (e.g. check quota).", "You exceeded your current quota,
# please check your plan and billing details." and "RESOURCE_EXHAUSTED: Maximum concurrent se" (its
# threads 184631, 177118 and 61037).
_TOO_MANY = 429
_INTERNAL = 1011
_QUOTA = ("exhausted", "quota")
# The SDK's code of a connection that was lost with no close (RFC 6455, 7.4.1): nobody's word.
_ABNORMAL = 1006
# What Google refuses for what the session asks for, or its key: its reference's "invalid
# argument", and "invalid/expired credentials, unsupported model/region". It says not to try those
# again (Troubleshooting, Retry strategy, read 2026-12-30).
_REFUSED = (1007, 1008)
# HTTP's one of its own refusals that can be tried again but for a quota's: Request Timeout.
_TIMED_OUT = 408

# How a session is lost, or refused.
_LOST = (errors.APIError, WebSocketException, OSError)

log = logging.getLogger(__name__)


class GeminiFailed(Exception):
    """The conversation has no model any more. Its text says of the SDK's error what it was, and
    never what it says."""


class _Activity(Enum):
    """Where a speech is, for a model that does not find it itself."""

    START = "start"
    END = "end"


class GeminiEngine:
    hearing_rate = HEARING_RATE
    voice_rate = VOICE_RATE

    def __init__(
        self, settings: GeminiSettings, key: str, conversation: Conversation, used: Used
    ) -> None:
        self.answer_wait = settings.answer_wait
        # Google's own API, whatever the environment says of another (GOOGLE_GENAI_USE_ENTERPRISE,
        # GOOGLE_GEMINI_BASE_URL): the key goes nowhere else.
        self._client = genai.Client(
            api_key=key,
            enterprise=False,
            http_options=types.HttpOptions(
                base_url=settings.url,
                api_version=settings.version,
                # The SDK gives websockets each of these that its connect takes.
                async_client_args={"close_timeout": settings.close_timeout},
            ),
        )
        self._events: asyncio.Queue[SpeechEvent | None] = asyncio.Queue()
        self._model = _Model(settings, self._client, conversation, used, self._events)
        self._ears = (
            _Ears(settings, self._client, conversation, used, self._model)
            if settings.detection == "manual"
            else None
        )
        self._running: asyncio.Task[None] | None = None

    async def events(self) -> AsyncGenerator[SpeechEvent]:
        self._running = asyncio.create_task(self._run())
        # What it said before it failed comes first.
        self._running.add_done_callback(lambda _: self._events.put_nowait(None))
        while (event := await self._events.get()) is not None:
            yield event
        await self._running

    async def _run(self) -> None:
        links = [self._model] if self._ears is None else [self._model, self._ears]
        try:
            await _until_one_ends(*(link.run() for link in links))
        except Exception as error:
            raise GeminiFailed(_what(error)) from None

    async def hear(self, pcm: bytes) -> None:
        (self._model if self._ears is None else self._ears).hear(pcm)

    async def interrupt(self, heard: float) -> None:
        await self._model.interrupt()

    async def drop(self) -> None:
        await self._model.drop()

    async def aclose(self) -> None:
        if self._running is not None:
            try:
                await self._model.finish()
            finally:
                self._running.cancel()
                # Its failure, if any, was told by events(), or nobody reads it any more.
                await asyncio.gather(self._running, return_exceptions=True)
        await self._client.aio.aclose()


class _Sessions(ABC):
    """The sessions of one model in one conversation, one after another."""

    def __init__(
        self,
        settings: GeminiSettings,
        client: genai.Client,
        conversation: Conversation,
        used: Used,
        model: str,
        life: float | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._conversation = conversation
        self._used = used
        self._name = model
        # Seconds after which a session is left, as Google closes it soon and says nothing.
        self._life = life
        # Those that failed since one lasted; and the seconds that the last pause before one took
        # at most.
        self._failures = 0
        self._pause = 0.0
        # Whether the session under way said anything of the conversation.
        self._spoke = False
        # What it said last that its turn under way took.
        self._usage: types.UsageMetadata | None = None
        # Whether Google said that it closes the session, and when it is left at the latest.
        self._closing = asyncio.Event()
        self._leave_by: float | None = None
        # Set while nothing is under way, so that a session can be left for another.
        self._free = asyncio.Event()
        self._free.set()

    async def run(self) -> None:
        """Hold one session after another, until ``attempts`` failed with none between them that
        lasted, or until Google refuses one that no other would do better than: the error of the
        last."""
        clock = asyncio.get_running_loop().time
        while True:
            began: float | None = None
            error: Exception | None = None
            self._spoke = False
            self._closing.clear()
            self._leave_by = None
            try:
                async with AsyncExitStack() as stack:
                    async with asyncio.timeout(self._settings.connect_timeout):
                        session = await stack.enter_async_context(
                            self._client.aio.live.connect(model=self._name, config=self._config())
                        )
                        began = clock()
                        await self._opened(session)
                    await _until_one_ends(self._hear(session), self._send(session), self._leave())
            except _LOST as lost:
                error = lost
            finally:
                # What a turn that did not end took.
                self._count()
            lasted = began is not None and clock() - began >= self._settings.lasting
            if began is not None:
                self._cut()
            if lasted:
                self._failures, self._pause = 0, 0.0
            if error is not None:
                await self._failed(error, opened=began is not None, lasted=lasted)
            if error is not None or not lasted:
                # However it ended, by a GoAway too: sessions that do not last are not opened one
                # upon the other. Each pause is twice the one before, less up to half of it at
                # random, so that conversations that Google cut together do not come back together
                # (Troubleshooting, Retry strategy).
                delay, most = self._settings.retry_delay, self._settings.retry_delay_max
                self._pause = min(max(delay, 2 * self._pause), most)
                await asyncio.sleep(self._pause * random.uniform(0.5, 1))

    async def _failed(self, error: Exception, *, opened: bool, lasted: bool) -> None:
        """Take a session's ``error``, or raise it when there is to be no other."""
        if _is_quota(error):
            self._refused()
            # The conversation ends for it, and lets go of this.
            await asyncio.Future()
        code = _code(error)
        if opened:
            unheard = not (self._spoke or lasted) and code is not None
        else:
            unheard = isinstance(error, TimeoutError) or not isinstance(error, OSError)
        # Google was reached, and closed a session that had said nothing: what it was opened with
        # is no good, or no longer.
        if unheard and not self._forget() and _is_final(code):
            raise error
        self._failures += 1
        if self._failures >= self._settings.attempts:
            raise error
        log.warning(
            "a conversation lost its model's session",
            extra={
                "conversation": str(self._conversation.id),
                "model": self._name,
                "problem": _what(error),
            },
        )

    async def _hear(self, session: AsyncSession) -> None:
        while True:
            # The SDK ends the iteration with each of the model's turns.
            async for message in session.receive():
                if message.go_away is not None:
                    now = asyncio.get_running_loop().time()
                    left = _seconds(message.go_away.time_left)
                    self._leave_by = now + max(0.0, left - self._settings.leave_margin)
                    self._closing.set()
                if message.server_content is not None or message.tool_call is not None:
                    self._spoke = True
                if message.usage_metadata is not None:
                    self._usage = message.usage_metadata
                if message.server_content is not None and message.server_content.turn_complete:
                    self._count()
                await self._said(session, message)

    def _count(self) -> None:
        """Tell what the turn that ends took. Google charges each turn for all that its session
        still holds, and says so in each one's last count, which comes with its turnComplete:
        those before it in the same turn are of the turn so far, and are not added (ADR-0034,
        decision 1)."""
        if self._usage is not None:
            self._tell(_units(self._usage))
            self._usage = None

    def _tell(self, units: Mapping[Kind, int], *, estimated: bool = False) -> None:
        self._used(Use(PROVIDER, self._name, units, estimated))

    async def _leave(self) -> None:
        """Return once the session is to be left: when Google is to close it, as soon as nothing
        is under way, or just before it does."""
        with suppress(TimeoutError):
            async with asyncio.timeout(self._life):
                await self._closing.wait()
        with suppress(TimeoutError):
            async with asyncio.timeout_at(self._leave_by):
                await self._free.wait()

    @abstractmethod
    def _config(self) -> types.LiveConnectConfig:
        """What the next session opens with."""

    @abstractmethod
    async def _opened(self, session: AsyncSession) -> None:
        """``session`` opened."""

    @abstractmethod
    async def _send(self, session: AsyncSession) -> None:
        """Give ``session`` what it hears, without an end."""

    @abstractmethod
    async def _said(self, session: AsyncSession, message: types.LiveServerMessage) -> None:
        """``message`` came."""

    @abstractmethod
    def _cut(self) -> None:
        """The session is no more, and what was under way in it with it."""

    @abstractmethod
    def _forget(self) -> bool:
        """Open no session with what the last one was to resume; whether it was to resume
        any."""

    @abstractmethod
    def _refused(self) -> None:
        """Google refused a session for its quota."""


@dataclass
class _Line:
    """What the person said in one speech, or the model in one answer."""

    role: str
    text: str = ""


class _Model(_Sessions):
    """The model that holds the conversation. What it says is put in ``events``."""

    def __init__(
        self,
        settings: GeminiSettings,
        client: genai.Client,
        conversation: Conversation,
        used: Used,
        events: asyncio.Queue[SpeechEvent | None],
    ) -> None:
        super().__init__(settings, client, conversation, used, settings.model)
        self._events = events
        # What it is to hear, in its order.
        self._heard: asyncio.Queue[bytes | _Activity] = asyncio.Queue()
        self._session: AsyncSession | None = None
        self._handle: str | None = None
        # What the next session is told first.
        self._telling: list[types.Content] = []
        # Whether the person speaks; whether it judges their last speech, of which it has said
        # nothing yet; and whether it answers, that speech or one before.
        self._speaking = False
        self._judging = False
        self._answering = False
        self._answers_last = False
        # Whether what it says, but for the answer that it goes on with, is thrown away until it
        # ends its turn, or hears the end of another speech: it is of a speech that was dropped, or
        # that the person went on from, or of an answer that was cut short.
        self._muted = False
        # Whether their last speech was dropped: nothing that it says is for them, but the answer
        # that it goes on with, until they speak again.
        self._dropped = False
        # Whether it said that it stopped, and has not ended its turn since.
        self._stopped = False
        # Whether a speech that it does not find itself is under way, for it; and how many such
        # wait to be given to it whole.
        self._activity = False
        self._waiting = 0
        # Whether a speech was ever found, or the log says that none was.
        self._found = False
        # What was said and answered; what the person said since, which goes with a dropped turn;
        # and the last of it, whose words come in no order with the rest.
        self._history: list[_Line] = []
        self._unanswered: list[_Line] = []
        self._person = _Line("user")
        self._answer = _Line("model")
        # Its words while it judges a speech, with no sound of an answer yet; and the byte of a
        # sample whose other half has not come.
        self._early = ""
        self._half = b""
        self._zone = _zone(conversation)
        # Set while no turn is under way that is still to be counted: one is from the first of its
        # speech, or of what the model says, to its turnComplete.
        self._counted = asyncio.Event()
        self._counted.set()
        # What that turn is estimated from: the last that was counted, before which the session
        # held the instructions alone, of a token for each character at most; and the bytes that
        # it was given of sound since, and that it gave.
        self._last = Counter({Kind.INPUT_TEXT: len(settings.instructions)})
        self._sound = 0
        self._voiced = 0

    # What the agent, and the ears, have of it.

    def hear(self, pcm: bytes) -> None:
        self._heard.put_nowait(pcm)

    def speech_started(self, held: bytes) -> None:
        """The person started speaking, by the ears: ``held`` is the sound of it so far."""
        self._started()
        self._waiting += 1
        self._heard.put_nowait(_Activity.START)
        self._heard.put_nowait(held)

    def speech_ended(self, text: str, language: str | None) -> None:
        """The person stopped speaking, by the ears, which wrote it down."""
        self._written(text, final=True, language=language)
        self._ended()
        self._heard.put_nowait(_Activity.END)

    def limit_reached(self) -> None:
        self._events.put_nowait(LimitReached())

    async def interrupt(self) -> None:
        forget_output(self._events, ends=True)
        if self._answering:
            self._mute()
            await self._stop()

    async def drop(self) -> None:
        if self._speaking:
            # They went on, and the agent had not read it yet: it drops what they said before.
            del self._unanswered[:-1]
            return
        self._unanswered.clear()
        self._dropped = True
        if self._answering and not self._answers_last:
            return
        forget_output(self._events, ends=False)
        if self._judging or self._answering:
            self._mute()
            await self._stop()

    async def finish(self) -> None:
        """The conversation is over: stop the turn under way, which nobody hears any more, for
        Google to count it, and wait for that count, ``count_timeout`` at most. A goodbye is always
        in one: the model waits for the result of its tool. A session that Google said it closes is
        left at once, and its turn estimated."""
        if self._counted.is_set():
            return
        self._speaking = False
        self._mute()
        with suppress(TimeoutError):
            async with asyncio.timeout(self._settings.count_timeout):
                await self._stop()
                await self._counted.wait()

    def _mute(self) -> None:
        self._muted = True
        self._judging = self._answering = False
        self._settle()

    async def _stop(self) -> None:
        """Stop what the model generates: a client content "will interrupt any current model
        generation". It has no turns, which would join the conversation, and asks for none."""
        if self._session is not None:
            # A session that is lost generates nothing.
            with suppress(ConnectionClosed):
                await self._session.send_client_content(turn_complete=False)

    # What its turns take.

    def _count(self) -> None:
        super()._count()
        if not self._counted.is_set():
            # The turn ended, or its session did, and Google never counted it.
            self._tell(self._estimated(), estimated=True)

    def _tell(self, units: Mapping[Kind, int], *, estimated: bool = False) -> None:
        super()._tell(units, estimated=estimated)
        self._last = Counter(units)
        self._voiced = 0
        if not self._speaking:
            # What a person says over the answer that this counts is of the next turn.
            self._sound = 0
        self._counted.set()

    def _estimated(self) -> dict[Kind, int]:
        """What the turn under way took, too much rather than too little: it was given what the last
        one was, that one's answer, and all the sound since, silences too; it gave the voice that
        came of it, and thought as much as the last."""
        last = self._last
        heard = _tokens(self._sound, HEARING_RATE)
        return {
            Kind.INPUT_TEXT: last[Kind.INPUT_TEXT] + last[Kind.OUTPUT_TEXT],
            Kind.INPUT_AUDIO: last[Kind.INPUT_AUDIO] + last[Kind.OUTPUT_AUDIO] + heard,
            Kind.INPUT_OTHER: last[Kind.INPUT_OTHER] + last[Kind.OUTPUT_OTHER],
            Kind.OUTPUT_AUDIO: _tokens(self._voiced, VOICE_RATE),
            Kind.THOUGHTS: last[Kind.THOUGHTS],
        }

    # The speech and the model's turn.

    def _started(self) -> None:
        self._events.put_nowait(SpeechStarted())
        # What it has not begun to say of the speech before, it was told too early; and what still
        # comes of an answer that it stopped is of no other.
        self._muted = self._muted or self._judging or self._stopped
        self._speaking, self._judging, self._answers_last = True, False, False
        self._dropped, self._found, self._early = False, True, ""
        self._person = _Line("user")
        self._unanswered.append(self._person)
        self._settle()

    def _ended(self) -> None:
        if not self._speaking:
            return
        self._events.put_nowait(SpeechEnded())
        self._speaking, self._judging, self._muted = False, True, False
        self._settle()

    def _written(self, text: str, *, final: bool, language: str | None) -> None:
        self._person.text += text
        self._events.put_nowait(Heard(text, final=final, language=language))

    def _answers(self) -> bool:
        """Whether what the model says now is of an answer, the one that it goes on with, or one
        to the person's last speech, which it then begins."""
        if self._answering:
            return True
        if self._muted or self._dropped:
            return False
        # Of this speech, if they still speak: it has not told of its end yet.
        self._ended()
        if not self._found:
            self._found = True
            log.warning(
                "a conversation's model answers, and tells of no speech that it found: none of "
                "its turns is told to the device",
                extra={"conversation": str(self._conversation.id), "model": self._name},
            )
        self._answering, self._answers_last, self._judging = True, True, False
        self._stopped = False
        self._answer = _Line("model")
        self._history += [*self._unanswered, self._answer]
        self._unanswered.clear()
        self._half = b""
        self._settle()
        if self._early:
            self._says(self._early)
            self._early = ""
        return True

    def _voices(self, data: bytes) -> None:
        """A piece of its voice, in whole samples: what is cut within one waits for the next. One
        that is thrown away is paid for all the same."""
        self._counted.clear()
        self._voiced += len(data)
        if self._answers():
            data = self._half + data
            whole = len(data) - len(data) % _SAMPLE
            self._half = data[whole:]
            if whole:
                self._events.put_nowait(Voice(data[:whole]))

    def _writes(self, text: str) -> None:
        """A piece of the text of what it says. Google sends an answer's last "before either
        generationComplete or interrupted", and yet "it doesn't imply any ordering" (its reference,
        and its SDK): so text alone begins no answer, which would take the person's next turn with
        the end of the last one."""
        if self._answering:
            self._says(text)
        elif self._judging:
            self._early += text
        elif not (self._muted or self._dropped):
            self._answer.text += text

    def _says(self, text: str) -> None:
        self._answer.text += text
        self._events.put_nowait(Said(text))

    def _ends(self, event: Finished | Waits) -> None:
        """The model says no more, by ``event``, until it hears more. What of is by where the
        person is: while it answers, of its answer; while they speak, or go on past a speech that
        was dropped, of what it judged before, since it has not heard this one whole; and else of
        their last speech, once. A wait can come after a silence that it told of the same
        speech."""
        if self._answering:
            self._events.put_nowait(event)
            self._answering = False
        elif self._speaking or self._muted or self._dropped:
            self._muted = self._judging = False
        elif self._judging or isinstance(event, Waits):
            self._events.put_nowait(event)
            self._judging = False
        self._answer.text += self._early
        self._early = ""
        self._settle()

    def _settle(self) -> None:
        if self._speaking or self._judging or self._answering:
            self._free.clear()
        else:
            self._free.set()

    # Its sessions.

    def _config(self) -> types.LiveConnectConfig:
        settings = self._settings
        languages = self._conversation.languages
        automatic = settings.detection == "automatic"
        detection = (
            types.AutomaticActivityDetection(silence_duration_ms=round(settings.silence * 1000))
            if automatic
            else types.AutomaticActivityDetection(disabled=True)
        )
        codes = _codes(settings.language_codes, languages)
        self._telling = self._told()
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            speech_config=types.SpeechConfig(
                language_code=codes[0] if codes else None,
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=settings.voice)
                ),
            ),
            system_instruction=settings.instructions.format(
                languages=", ".join(languages), now=_local_time(self._zone)
            ),
            tools=[types.Tool(function_declarations=[_END])],
            realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=detection),
            # The ears write down what the person says, when it has them.
            input_audio_transcription=types.AudioTranscriptionConfig() if automatic else None,
            output_audio_transcription=types.AudioTranscriptionConfig(),
            # Without it, a session with sound ends after 15 minutes. It bounds what a turn takes.
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=settings.context_trigger,
                sliding_window=types.SlidingWindow(target_tokens=settings.context_target),
            ),
            session_resumption=types.SessionResumptionConfig(handle=self._handle),
            history_config=(
                types.HistoryConfig(initial_history_in_client_content=True)
                if self._telling
                else None
            ),
        )

    def _told(self) -> list[types.Content]:
        """What a session that resumes no other is told first: what was said, but in the turns
        that were dropped, and what it is asked, or hears, itself."""
        if self._handle is not None:
            return []
        # Those that wait to be heard are the last of them.
        rest = 0 if self._judging and not self._waiting else len(self._unanswered) - self._waiting
        return _contents([*self._history, *self._unanswered[: max(0, rest)]])

    async def _opened(self, session: AsyncSession) -> None:
        self._session = session
        # Nothing of another speech is under way in it.
        self._muted = self._stopped = False
        if self._telling:
            await session.send_client_content(turns=self._telling, turn_complete=True)
        if self._judging and not self._waiting:
            # The last session was lost with it. The turn waits, within its input_wait, which
            # begins again.
            self._counted.clear()
            await session.send_client_content(turns=_contents(self._unanswered), turn_complete=True)
            self._events.put_nowait(SpeechEnded())

    async def _send(self, session: AsyncSession) -> None:
        if self._activity:
            # The rest of a speech whose beginning another session heard.
            await self._begin(session)
        while True:
            match await self._heard.get():
                case _Activity.START:
                    self._activity = True
                    await self._begin(session)
                case _Activity.END:
                    self._activity = False
                    await session.send_realtime_input(activity_end=types.ActivityEnd())
                    self._waiting -= 1
                case pcm:
                    self._sound += len(pcm)
                    await session.send_realtime_input(audio=_blob(pcm))

    async def _begin(self, session: AsyncSession) -> None:
        self._counted.clear()
        await session.send_realtime_input(activity_start=types.ActivityStart())

    async def _said(self, session: AsyncSession, message: types.LiveServerMessage) -> None:
        update = message.session_resumption_update
        if update is not None and update.new_handle:
            self._handle = update.new_handle
        if message.voice_activity is not None:
            match message.voice_activity.voice_activity_type:
                case types.VoiceActivityType.ACTIVITY_START:
                    self._counted.clear()
                    self._started()
                case types.VoiceActivityType.ACTIVITY_END:
                    self._ended()
        if message.tool_call is not None:
            await self._called(session, message.tool_call.function_calls or [])
        if message.server_content is not None:
            self._content(message.server_content)

    def _content(self, content: types.LiveServerContent) -> None:
        if (heard := content.input_transcription) is not None:
            self._written(
                heard.text or "", final=bool(heard.finished), language=heard.language_code
            )
        if content.model_turn is not None:
            for part in content.model_turn.parts or []:
                if part.inline_data is not None and part.inline_data.data:
                    self._voices(part.inline_data.data)
        if (said := content.output_transcription) is not None and said.text:
            self._writes(said.text)
        if content.interrupted:
            if self._answering:
                self._events.put_nowait(Stopped())
            # What still comes of it, as the person speaks, is of no other speech.
            self._stopped, self._answering = True, False
            self._muted = self._muted or self._speaking
            self._settle()
        ended = bool(content.turn_complete)
        waits = (
            bool(content.waiting_for_input)
            or content.turn_complete_reason is types.TurnCompleteReason.NEED_MORE_INPUT
        )
        if ended and self._stopped:
            # The end of what it stopped saying, which it said already, whatever else it is at. It
            # may judge the next speech by now.
            self._stopped = self._muted = ended = False
        if waits:
            self._ends(Waits())
        elif ended and content.interaction_status is not types.InteractionStatus.IN_PROGRESS:
            self._ends(Finished())
        if content.turn_complete:
            # What came with the end was of the turn that it ended, counted already (_hear). A
            # speech since, or more of the answer, is of another.
            self._voiced = 0
            if self._free.is_set():
                self._counted.set()
            else:
                self._counted.clear()

    async def _called(self, session: AsyncSession, calls: Sequence[types.FunctionCall]) -> None:
        self._counted.clear()
        for call in calls:
            # Not said to it by who speaks on over the answer in which it calls, nor in a speech
            # that is no more.
            past = self._speaking if self._answering else self._muted or self._dropped
            if call.name == _END.name and not past:
                self._events.put_nowait(Goodbye())
                continue
            if self._answers():
                self._events.put_nowait(ToolCalled())
            # The model waits for a result, whatever it called.
            problem = "there is no such tool" if call.name != _END.name else "not said any more"
            await session.send_tool_response(
                function_responses=types.FunctionResponse(
                    id=call.id, name=call.name, response={"error": problem}
                )
            )

    def _cut(self) -> None:
        self._session = None
        if self._answering:
            self._events.put_nowait(Finished())
            self._answering = False
        going_on = self._speaking and self._settings.detection == "automatic"
        if going_on or self._judging:
            # No model judged it, and nobody is to be cut off for that: the turn stays open for
            # them to go on, for the rest of it, which the next session hears as a speech of its
            # own, or for what the next says of it, which is asked when there are words to ask by.
            self._events.put_nowait(SpeechEnded())
            self._events.put_nowait(Waits())
            self._speaking = self._speaking and not going_on
            words = bool(_contents(self._unanswered))
            self._judging = self._judging and (words or self._waiting > 0)
        self._early = ""
        self._settle()

    def _forget(self) -> bool:
        # Google may no longer resume the conversation by it: the next session is told of it.
        forgot, self._handle = self._handle is not None, None
        return forgot

    def _refused(self) -> None:
        self.limit_reached()


class _Ears(_Sessions):
    """Gemini Transcribe Live, which finds where each speech begins and ends for ``model``. Its
    first words after a finished transcript begin one, and the finished transcript, "emitted when
    the speaker pauses", ends it."""

    def __init__(
        self,
        settings: GeminiSettings,
        client: genai.Client,
        conversation: Conversation,
        used: Used,
        model: _Model,
    ) -> None:
        super().__init__(
            settings, client, conversation, used, settings.transcriber, settings.transcriber_life
        )
        self._model = model
        self._heard: asyncio.Queue[bytes] = asyncio.Queue()
        # The last of what was heard outside a speech: its first words come after its sound.
        self._held: deque[bytes] = deque()
        self._speaking = False

    def hear(self, pcm: bytes) -> None:
        self._heard.put_nowait(pcm)
        if self._speaking:
            self._model.hear(pcm)
            return
        self._held.append(pcm)
        most = round(self._settings.lead * HEARING_RATE) * _SAMPLE
        while sum(map(len, self._held)) - len(self._held[0]) >= most:
            self._held.popleft()

    def _config(self) -> types.LiveConnectConfig:
        return types.LiveConnectConfig(
            response_modalities=[types.Modality.TEXT],
            input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=_codes(
                    self._settings.transcriber_language_codes, self._conversation.languages
                )
            ),
        )

    async def _opened(self, session: AsyncSession) -> None:
        """It is told nothing."""

    def _forget(self) -> bool:
        """Each session is new."""
        return False

    async def _send(self, session: AsyncSession) -> None:
        while True:
            await session.send_realtime_input(audio=_blob(await self._heard.get()))

    async def _said(self, session: AsyncSession, message: types.LiveServerMessage) -> None:
        if (content := message.server_content) is None:
            return
        if (heard := content.interim_input_transcription) is not None and heard.text:
            self._starts()
        heard = content.input_transcription
        if heard is not None and (heard.text or self._speaking):
            self._starts()
            self._ends(heard.text or "", heard.language_code)

    def _starts(self) -> None:
        if self._speaking:
            return
        self._speaking = True
        self._free.clear()
        self._model.speech_started(b"".join(self._held))
        self._held.clear()

    def _ends(self, text: str, language: str | None) -> None:
        self._speaking = False
        self._free.set()
        self._model.speech_ended(text, language)

    def _cut(self) -> None:
        if self._speaking:
            self._ends("", None)

    def _refused(self) -> None:
        self._model.limit_reached()


async def _until_one_ends(*works: Coroutine[Any, Any, None]) -> None:
    """Do ``works`` together until one ends, or fails: this raises the error of the first that
    did, in their order."""
    tasks = [asyncio.create_task(work) for work in works]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        # The errors of the others say nothing more, and asyncio would log them whole.
        await asyncio.gather(*tasks, return_exceptions=True)


def _units(usage: types.UsageMetadata) -> dict[Kind, int]:
    """What ``usage`` counts, by how Google charges for it: with the prompt, what its tools gave
    the model; and beside the answer, what it thought. What Google does not break down, such as
    the prompt's formatting, is of another kind. The words that it wrote down are in none of its
    counts."""
    prompt = [*(usage.prompt_tokens_details or []), *(usage.tool_use_prompt_tokens_details or [])]
    prompted = (usage.prompt_token_count or 0) + (usage.tool_use_prompt_token_count or 0)
    answer, answered = usage.response_tokens_details or [], usage.response_token_count or 0
    units = {Kind.THOUGHTS: usage.thoughts_token_count or 0}
    for text, audio, other, details, counted in (
        (Kind.INPUT_TEXT, Kind.INPUT_AUDIO, Kind.INPUT_OTHER, prompt, prompted),
        (Kind.OUTPUT_TEXT, Kind.OUTPUT_AUDIO, Kind.OUTPUT_OTHER, answer, answered),
    ):
        units[text] = _of(types.MediaModality.TEXT, details)
        units[audio] = _of(types.MediaModality.AUDIO, details)
        units[other] = max(0, counted - units[text] - units[audio])
    return units


def _of(modality: types.MediaModality, details: Sequence[types.ModalityTokenCount]) -> int:
    return sum(each.token_count or 0 for each in details if each.modality is modality)


def _tokens(sound: int, rate: int) -> int:
    """What Google counts for ``sound`` bytes, at ``rate`` samples a second."""
    return math.ceil(sound * _TOKENS_A_SECOND / (rate * _SAMPLE))


def _blob(pcm: bytes) -> types.Blob:
    return types.Blob(data=pcm, mime_type=_AUDIO)


def _codes(known: Mapping[str, str], languages: Sequence[str]) -> list[str]:
    """Google's codes of ``languages``, in their order, but those that it has none for: by each
    tag's primary language (RFC 5646, 2.2.1)."""
    primaries = [language.casefold().partition("-")[0] for language in languages]
    return [known[primary] for primary in dict.fromkeys(primaries) if primary in known]


def _contents(lines: Sequence[_Line]) -> list[types.Content]:
    """``lines`` as the model is told them, but those with no words."""
    return [
        types.Content(role=line.role, parts=[types.Part(text=line.text)])
        for line in lines
        if line.text.strip()
    ]


def _zone(conversation: Conversation) -> ZoneInfo:
    """The time zone of ``conversation``'s device, or UTC when the cloud's tzdata has none of its
    name: a device names it by its own tzdata."""
    try:
        return ZoneInfo(conversation.time_zone)
    except ZoneInfoNotFoundError, ValueError, OSError:
        log.warning(
            "a conversation's device is in a time zone that the cloud does not know",
            extra={"conversation": str(conversation.id)},
        )
        return ZoneInfo("UTC")


def _local_time(zone: ZoneInfo) -> str:
    return datetime.now(zone).strftime(f"%A %Y-%m-%d %H:%M, {zone.key}")


def _seconds(duration: str | None) -> float:
    """The seconds of a protocol buffer's Duration in JSON, such as ``9.5s``; none, for one that
    is missing or is none."""
    try:
        return float((duration or "").removesuffix("s"))
    except ValueError:
        return 0.0


def _code(error: BaseException) -> int | None:
    """The code that Google gave with ``error``: HTTP's, or the WebSocket's as it closed. None
    for a connection that was lost, or never made."""
    match error:
        case errors.APIError() if error.code != _ABNORMAL:
            return error.code
        case InvalidStatus():
            return error.response.status_code
        case ConnectionClosed() if error.rcvd is not None:
            return error.rcvd.code
    return None


def _is_quota(error: Exception) -> bool:
    """Whether Google refused a session, or closed it, as a quota ran out. What it says of it is
    read for that alone."""
    code = _code(error)
    if code != _INTERNAL:
        return code == _TOO_MANY
    reason = ""
    match error:
        case errors.APIError():
            # Of a close, the SDK keeps the reason here.
            reason = str(error.details)
        case ConnectionClosed() if error.rcvd is not None:
            reason = error.rcvd.reason
    return any(sign in reason.casefold() for sign in _QUOTA)


def _is_final(code: int | None) -> bool:
    """Whether Google refused a session by ``code`` for what it asked, as it would the next."""
    if code is None:
        return False
    return code in _REFUSED or (400 <= code < 500 and code != _TIMED_OUT)


def _what(error: Exception) -> str:
    """What ``error`` is, its code and where it comes from, and nothing that it says: it can hold
    what someone said."""
    code = _code(error)
    at = traceback.extract_tb(error.__traceback__)[-1]
    named = type(error).__name__ if code is None else f"{type(error).__name__} {code}"
    return f"{named} ({Path(at.filename).name}:{at.lineno})"

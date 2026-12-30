# SPDX-License-Identifier: MIT
"""The echo engine: it says back what it hears, with no model and no key
(docs/decisions/0032-the-agent-process.md, decision 3). It holds a conversation in development and
in the tests, where a device hears whether its microphone reaches the cloud, and the cloud's
voice reaches it, as LiveKit's own echo agents do.

It tells speech from silence by how loud it is. Its speeches have no words, for it writes nothing
down: one too short is a noise, and any other gets its own sound for an answer."""

import array
import asyncio
import math
from collections.abc import AsyncGenerator

from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.domain.speech import (
    Finished,
    Heard,
    SpeechEnded,
    SpeechEvent,
    SpeechStarted,
    Voice,
    forget_output,
)
from ai_cloud.conversation.settings import EchoSettings

# Samples a second that it hears, and says back: wideband speech's (ITU-T G.722).
RATE = 16_000
_SAMPLE = 2
# The largest that a 16-bit sample holds.
_FULL_SCALE = 32_768


class EchoEngine:
    hearing_rate = RATE
    voice_rate = RATE

    def __init__(self, settings: EchoSettings, conversation: Conversation) -> None:
        self.answer_wait = settings.answer_wait
        self._settings = settings
        self._events: asyncio.Queue[SpeechEvent] = asyncio.Queue()
        # The speech under way, its silence included; None outside of one. It keeps the last
        # ``longest`` seconds of it.
        self._speech: bytearray | None = None
        # Seconds of it, and of the silence at its end.
        self._lasted = 0.0
        self._quiet = 0.0

    async def events(self) -> AsyncGenerator[SpeechEvent]:
        while True:
            yield await self._events.get()

    async def hear(self, pcm: bytes) -> None:
        loud = _loudness(pcm) >= self._settings.level
        if self._speech is None:
            if not loud:
                return
            self._speech, self._lasted = bytearray(), 0.0
            self._events.put_nowait(SpeechStarted())
        seconds = len(pcm) / (RATE * _SAMPLE)
        self._lasted += seconds
        self._quiet = 0.0 if loud else self._quiet + seconds
        self._speech += pcm
        del self._speech[: -_bytes(self._settings.longest + self._settings.silence)]
        if self._quiet >= self._settings.silence:
            self._answer(bytes(self._speech[: -_bytes(self._quiet)]))

    def _answer(self, speech: bytes) -> None:
        self._events.put_nowait(SpeechEnded())
        self._events.put_nowait(Heard("", final=True))
        if self._lasted - self._quiet >= self._settings.shortest:
            self._events.put_nowait(Voice(speech))
        self._events.put_nowait(Finished())
        self._speech = None

    async def interrupt(self, heard: float) -> None:
        forget_output(self._events, ends=True)

    async def drop(self) -> None:
        forget_output(self._events, ends=False)

    async def aclose(self) -> None:
        self._speech = None


def _bytes(seconds: float) -> int:
    """The bytes of ``seconds`` of audio, of whole samples."""
    return round(seconds * RATE) * _SAMPLE


def _loudness(pcm: bytes) -> float:
    """The root mean square of ``pcm``'s samples, of the largest that one holds."""
    samples = array.array("h", pcm)
    if not samples:
        return 0.0
    return math.sqrt(sum(each * each for each in samples) / len(samples)) / _FULL_SCALE

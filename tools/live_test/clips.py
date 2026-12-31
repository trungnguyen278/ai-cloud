# SPDX-License-Identifier: MIT
"""The clips: recorded from this machine's microphone, looked over, and read again. Each is a WAV
file as the engine hears sound: 16-bit samples, one channel, 16,000 a second."""

import hashlib
import math
import wave
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from ai_cloud.conversation.adapters.gemini import HEARING_RATE
from tools.live_test.settings import ClipSettings, RecordingSettings

# The stretch by which loudness is taken, in seconds, and the most that a sample holds.
_STRETCH = 0.02
_FULL = 32768
_SAMPLE = 2


class Unusable(Exception):
    """A microphone that gives no sound, or a file that is no clip, in plain words."""


@dataclass(frozen=True)
class Clip:
    """A recording, and where the speech in it is, in seconds."""

    name: str
    pcm: bytes
    begins: float
    ends: float
    # Each quiet within the speech.
    gaps: tuple[tuple[float, float], ...] = ()

    @property
    def seconds(self) -> float:
        return _seconds(self.pcm)

    @property
    def gap(self) -> tuple[float, float]:
        """The longest quiet within the speech."""
        return max(self.gaps, key=lambda each: each[1] - each[0], default=(0, 0))

    @property
    def middle(self) -> float:
        """In its longest quiet, or halfway through a speech that has none."""
        return sum(self.gap if self.gap[1] > self.gap[0] else (self.begins, self.ends)) / 2

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.pcm).hexdigest()


def path(folder: Path, name: str) -> Path:
    return folder / f"{name}.wav"


def read(folder: Path, name: str, settings: RecordingSettings) -> Clip:
    try:
        with wave.open(str(path(folder, name)), "rb") as file:
            shape, pcm = file.getparams()[:3], file.readframes(file.getnframes())
    except wave.Error, EOFError:
        shape, pcm = None, b""
    if shape != (1, _SAMPLE, HEARING_RATE):
        raise Unusable(f"{name}.wav is not as this tool records it.")
    return _clip(name, pcm, settings)


def write(folder: Path, clip: Clip) -> None:
    with wave.open(str(path(folder, clip.name)), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(_SAMPLE)
        file.setframerate(HEARING_RATE)
        file.writeframes(clip.pcm)


def record(
    name: str,
    wanted: ClipSettings,
    settings: RecordingSettings,
    silence: float,
    listen: Callable[[], bytes],
    say: Callable[[str], None],
) -> Clip:
    """``name``, by what ``listen`` hears, again and again until nothing is wrong with it. A quiet
    of ``silence`` seconds ends a speech, but for the pause that is ``wanted`` in it."""
    while True:
        heard = listen()
        # What is kept is looked over: without a noise around the speech, less of it is quiet.
        clip = _trimmed(_clip(name, heard[: len(heard) - _bytes(settings.key)], settings), settings)
        if (problem := _problem(clip, wanted, settings, silence)) is None:
            return clip
        say(f"  {problem} Once more, please.")


def microphone(ask: Callable[[str], str]) -> bytes:
    """What the microphone hears between two presses of Enter."""
    # Only the recording needs it: the library of sound is not on every machine that tests this.
    import sounddevice

    pieces: list[bytes] = []
    ask("  Press Enter, wait a moment, then say it.")
    try:
        with sounddevice.RawInputStream(
            samplerate=HEARING_RATE,
            channels=1,
            dtype="int16",
            callback=lambda sound, frames, time, status: pieces.append(bytes(sound)),
        ):
            ask("  Recording. Once you have said it, wait a moment, then press Enter.")
    except sounddevice.PortAudioError as error:
        raise Unusable(f"This PC gives no sound of a microphone: {error}") from None
    return b"".join(pieces)


def _problem(
    clip: Clip, wanted: ClipSettings, settings: RecordingSettings, silence: float
) -> str | None:
    """What is wrong with ``clip``, in plain words."""
    if max(_loudness(clip.pcm), default=0) < settings.quiet:
        return (
            "Hardly anything was heard: is the microphone on, and may programs use it (Windows, "
            "Settings, Privacy & security, Microphone)?"
        )
    if clip.ends == 0:
        return "No speech was found in it."
    if sum(1 for each in array("h", clip.pcm) if not -_FULL < each < _FULL - 1) > settings.full:
        return "It is too loud for the microphone: speak less loudly, or further from it."
    # What is played for its noise alone has no end that anything is measured from.
    if not wanted.say:
        return None
    if min(clip.begins, clip.seconds - clip.ends) < settings.apart:
        return (
            "It begins or ends in the middle of a sound. Wait a moment before you speak, and "
            "before you press Enter. If you did, the room is too loud."
        )
    if (pause := clip.gap[1] - clip.gap[0]) < wanted.pause:
        return f"Its longest pause is {pause:.1f} seconds, and it needs {wanted.pause:g}."
    if sum(1 for gap in clip.gaps if gap[1] - gap[0] >= silence) > bool(wanted.pause):
        return (
            "It has a silence in it that would end your turn, or a noise long before or after the "
            "words. Say it in one go."
        )
    return None


def _clip(name: str, pcm: bytes, settings: RecordingSettings) -> Clip:
    loudness = _loudness(pcm)
    least = max(loudness, default=0) * settings.loudness
    apart, shortest = (round(each / _STRETCH) for each in (settings.apart, settings.shortest))
    # The speech, by the numbers of the stretches at which each part of it begins and ends.
    speech: list[list[int]] = []
    for number, loud in enumerate(loudness):
        if loud <= least:
            continue
        if speech and number - speech[-1][1] < apart:
            speech[-1][1] = number + 1
        else:
            speech.append([number, number + 1])
    speech = [each for each in speech if each[1] - each[0] >= shortest]
    if not speech:
        return Clip(name, pcm, 0, 0)
    gaps = tuple((one[1] * _STRETCH, next_[0] * _STRETCH) for one, next_ in pairwise(speech))
    return Clip(name, pcm, speech[0][0] * _STRETCH, speech[-1][1] * _STRETCH, gaps)


def _trimmed(clip: Clip, settings: RecordingSettings) -> Clip:
    """``clip`` with ``margin`` of what is around its speech, where it has any."""
    if clip.ends == 0:
        return clip
    begin = _bytes(max(0.0, clip.begins - settings.margin))
    return _clip(clip.name, clip.pcm[begin : _bytes(clip.ends + settings.margin)], settings)


def _loudness(pcm: bytes) -> list[float]:
    """The root mean square of each stretch of ``pcm``, of the most that a sample holds."""
    samples = array("h", pcm)
    size = round(_STRETCH * HEARING_RATE)
    return [
        math.sqrt(sum(each * each for each in samples[at : at + size]) / size) / _FULL
        for at in range(0, len(samples) - size + 1, size)
    ]


def _bytes(seconds: float) -> int:
    return round(seconds * HEARING_RATE) * _SAMPLE


def _seconds(pcm: bytes) -> float:
    return len(pcm) / (HEARING_RATE * _SAMPLE)

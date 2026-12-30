# SPDX-License-Identifier: MIT
"""The live test's recordings: what is found in them, and what is wrong with them."""

import sys
import wave
from array import array
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from live_model import quiet, tone

from tools.live_test import clips, settings
from tools.live_test.clips import Clip

SHIPPED, _ = settings.load()
RECORDING = SHIPPED.recording
QUESTION, PAUSE = SHIPPED.clips["question"], SHIPPED.clips["pause"]


def recorded(*heard: bytes, name: str = "question") -> tuple[Clip, list[str]]:
    """The clip that is kept of what the microphone ``heard``, all of it, and what was said."""
    takes, said = list(heard), []
    clip = clips.record(
        name, SHIPPED.clips[name], RECORDING, SHIPPED.silence, lambda: takes.pop(0), said.append
    )
    assert takes == []
    return clip, said


def test_a_recording_is_kept_from_just_before_its_speech_to_just_after() -> None:
    hum = array("h", [40, -40] * 8000).tobytes()
    clip, said = recorded(hum + tone(1, 5000) + quiet(0.5) + tone(0.6, 5000) + hum + quiet(0.2))
    assert said == []
    assert clip.pcm == (
        hum[-2 * 4800 :] + tone(1, 5000) + quiet(0.5) + tone(0.6, 5000) + hum[: 2 * 4800]
    )
    assert (clip.begins, clip.ends) == pytest.approx((0.3, 2.4))
    assert clip.gap == pytest.approx((1.3, 1.8))
    assert clip.middle == pytest.approx(1.55)
    assert clip.seconds == pytest.approx(2.7)


def test_neither_the_key_nor_a_click_is_speech() -> None:
    key = tone(0.15, 30000)
    clip, said = recorded(quiet(1) + tone(0.06, 9000) + quiet(1) + tone(1, 5000) + quiet(1) + key)
    assert said == []
    assert (clip.begins, clip.ends) == pytest.approx((0.3, 1.3))
    assert clip.gap == (0, 0)
    # A speech without a pause is broken off halfway.
    assert clip.middle == pytest.approx(0.8)
    # A short quiet is within a word.
    clip, _ = recorded(quiet(1) + tone(0.5, 5000) + quiet(0.1) + tone(0.5, 5000) + quiet(1))
    assert clip.gap == (0, 0)
    # Of several, the longest is where the sentence pauses.
    word = tone(0.5, 5000)
    clip, _ = recorded(quiet(1) + word + quiet(0.7) + word + quiet(0.5) + word + quiet(1))
    assert clip.gap == pytest.approx((0.8, 1.5))


def test_a_recording_with_something_wrong_is_asked_for_again() -> None:
    good = quiet(0.5) + tone(1, 5000) + quiet(2.2) + tone(1, 5000) + quiet(0.5)
    clip, said = recorded(
        b"",
        array("h", [100, -100] * 16000).tobytes(),
        quiet(1) + tone(0.06, 9000) + quiet(1),
        quiet(0.5) + tone(1, 5000) + quiet(1.2) + tone(1, 5000) + quiet(0.5),
        good,
        name="pause",
    )
    assert clip.gap == pytest.approx((1.3, 3.5))
    silent, still, click, short = said
    assert silent == still
    assert "is the microphone on" in silent
    assert "No speech was found" in click
    assert "Its longest pause is 1.2 seconds, and it needs 2." in short


WORD, FAN = tone(1, 5000), array("h", [300, -300] * 8000).tobytes()


@pytest.mark.parametrize(
    ("heard", "says"),
    [
        # Begun too early; ended too early; and a fan, whose noise is of the speech throughout.
        (WORD + quiet(1), "in the middle of a sound"),
        (quiet(1) + WORD + quiet(0.2), "in the middle of a sound"),
        (FAN + WORD + FAN, "the room is too loud"),
        # A sound a second after the speech, which its end would be taken from.
        (quiet(1) + WORD + quiet(1) + tone(0.15, 5000) + quiet(1), "in one go"),
        (quiet(1) + tone(1, 32767) + quiet(1), "too loud for the microphone"),
        # A loud noise hides a breath, until what is kept is looked over without it.
        (
            quiet(0.5) + tone(0.06, 30000) + quiet(0.5) + WORD + tone(1, 600) + quiet(1),
            "in the middle of a sound",
        ),
    ],
)
def test_a_recording_whose_end_would_be_wrong_is_asked_for_again(heard: bytes, says: str) -> None:
    good = quiet(1) + WORD + quiet(1)
    clip, said = recorded(heard, good)
    assert len(said) == 1
    assert says in said[0]
    assert clip.ends == pytest.approx(1.3)


def test_a_pause_that_is_asked_for_is_the_only_one() -> None:
    good = quiet(1) + WORD + quiet(2.2) + WORD + quiet(1)
    noise = quiet(1) + tone(0.15, 5000) + quiet(1)
    _, said = recorded(good[: -len(quiet(1))] + noise, good, name="pause")
    assert len(said) == 1
    assert "in one go" in said[0]


def test_the_noise_of_a_television_may_begin_and_end_anywhere() -> None:
    clip, said = recorded(WORD + quiet(1) + WORD + quiet(0.2), name="television")
    assert said == []
    assert clip.seconds == pytest.approx(3)


def test_a_clip_is_read_as_it_was_written(tmp_path: Path) -> None:
    clip, _ = recorded(quiet(0.5) + tone(1, 5000) + quiet(0.5))
    clips.write(tmp_path, clip)
    assert clips.read(tmp_path, "question", RECORDING) == clip


@pytest.mark.parametrize("rate", [None, 48_000])
def test_a_file_that_is_no_clip_is_named(tmp_path: Path, rate: int | None) -> None:
    path = clips.path(tmp_path, "question")
    if rate is None:
        path.write_bytes(b"ID3 a phone's own format")
    else:
        with wave.open(str(path), "wb") as file:
            file.setparams((1, 2, rate, 0, "NONE", ""))
            file.writeframes(tone(1, 5000))
    with pytest.raises(clips.Unusable, match=r"question\.wav is not as this tool records it"):
        clips.read(tmp_path, "question", RECORDING)


class Microphone:
    """``sounddevice``, whose stream hears two pieces of sound once it is open."""

    PortAudioError = RuntimeError

    def __init__(self, *, works: bool = True) -> None:
        self.works = works
        self.asked: dict[str, Any] = {}

    @contextmanager
    def RawInputStream(self, *, callback: Callable[..., None], **asked: Any) -> Iterator[None]:
        if not self.works:
            raise self.PortAudioError("Error querying device -1")
        self.asked = asked
        callback(memoryview(b"ab"), 1, None, None)
        yield
        callback(memoryview(b"cd"), 1, None, None)


def test_the_microphone_hears_between_two_presses_of_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    microphone = Microphone()
    monkeypatch.setitem(sys.modules, "sounddevice", microphone)
    prompts: list[str] = []
    assert clips.microphone(lambda prompt: prompts.append(prompt) or "") == b"abcd"
    assert ["Press Enter, wait" in prompts[0], "Recording." in prompts[1]] == [True, True]
    assert microphone.asked == {"samplerate": 16_000, "channels": 1, "dtype": "int16"}
    monkeypatch.setitem(sys.modules, "sounddevice", Microphone(works=False))
    with pytest.raises(clips.Unusable, match="no sound of a microphone"):
        clips.microphone(lambda prompt: "")

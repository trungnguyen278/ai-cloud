# SPDX-License-Identifier: MIT
"""The live test's settings, ``live_test.toml``, and those of the engine that it tests."""

import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from ai_cloud.conversation.settings import ConversationSettings
from ai_cloud.shared.config import Settings, load_config

FILE = Path(__file__).with_name("live_test.toml")

Seconds = Annotated[float, Field(gt=0)]


class QuotaSettings(Settings):
    tokens: Annotated[int, Field(gt=0)]
    questions: Annotated[int, Field(gt=0)]


class RecordingSettings(Settings):
    loudness: Annotated[float, Field(gt=0, lt=1)]
    apart: Seconds
    shortest: Seconds
    margin: Seconds
    key: Seconds
    quiet: Annotated[float, Field(gt=0, lt=1)]
    full: Annotated[int, Field(ge=0)]


class VariantSettings(Settings):
    detection: Literal["automatic", "manual"]
    silence: Seconds


class ClipSettings(Settings):
    say: str
    how: str
    expects: list[str] = Field(default_factory=list)
    pause: float = 0


class LiveTestSettings(Settings):
    # Each is explained where it is set, in live_test.toml.
    environment: str
    languages: list[str]
    time_zone: str
    repeats: Annotated[int, Field(ge=1)]
    most: Annotated[float, Field(gt=0)]
    tokens_per_minute: Annotated[int, Field(gt=0)]
    piece: Seconds
    rest: Seconds
    patience: Seconds
    offline: Annotated[int, Field(ge=1)]
    into: Seconds
    count_timeout: Seconds
    hour: Seconds
    answer: Seconds
    long_answer: Seconds
    near: Seconds
    quota: QuotaSettings
    recording: RecordingSettings
    variants: dict[str, VariantSettings]
    clips: dict[str, ClipSettings]

    @property
    def silence(self) -> float:
        """The longest quiet that a speech may have: any more ends it, in every variant."""
        return max(each.silence for each in self.variants.values())


def load() -> tuple[LiveTestSettings, ConversationSettings]:
    """The live test's settings, and the conversations' as the agent of this machine has them."""
    settings = LiveTestSettings.from_config(tomllib.loads(FILE.read_text("utf-8")))
    cloud = load_config(settings.environment)
    return settings, ConversationSettings.from_config(cloud["conversation"])

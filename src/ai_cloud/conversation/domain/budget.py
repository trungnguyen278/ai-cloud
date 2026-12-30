# SPDX-License-Identifier: MIT
"""What the conversations use of their models, as each provider counts it, and the budget that
a day of it may take, in US dollars at the providers' prices
(docs/decisions/0034-metering-and-the-daily-budget.md). Nothing here names a conversation, nor
holds a word of one: a day's use is the whole cloud's (PRIV-4, PRIV-5)."""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

# The tokens that a price is of, as the providers give theirs.
_PRICED = 1_000_000


class Kind(StrEnum):
    """What a provider counts, by how it charges for it: a store's ``kind``."""

    INPUT_TEXT = "input_text_tokens"
    INPUT_AUDIO = "input_audio_tokens"
    # What it is given that is neither, or that its provider does not say what it is.
    INPUT_OTHER = "input_other_tokens"
    OUTPUT_TEXT = "output_text_tokens"
    OUTPUT_AUDIO = "output_audio_tokens"
    OUTPUT_OTHER = "output_other_tokens"
    # What the model wrote for itself, before it answered.
    THOUGHTS = "thoughts_tokens"


@dataclass(frozen=True)
class Use:
    """What a model says that it took, since it last said; or, ``estimated``, what it is held to
    have taken when its provider never said."""

    provider: str
    model: str
    units: Mapping[Kind, int]
    estimated: bool = False


@dataclass(frozen=True)
class Line:
    """What a day took of one kind, of one model: how much, and what it costs, in US dollars. What
    its provider never counted is in a line of its own, ``estimated``."""

    provider: str
    model: str
    kind: Kind
    units: int
    cost: Decimal
    estimated: bool = False


@dataclass(frozen=True)
class Prices:
    """A model's, in US dollars for a million tokens."""

    input_text: Decimal
    input_audio: Decimal
    output_text: Decimal
    output_audio: Decimal

    def cost(self, kind: Kind, units: int) -> Decimal:
        """What ``units`` of ``kind`` cost: thoughts, as the text that they are; and what is
        neither text nor sound, or may be either, as the dearer of the two."""
        match kind:
            case Kind.INPUT_TEXT:
                price = self.input_text
            case Kind.INPUT_AUDIO:
                price = self.input_audio
            case Kind.INPUT_OTHER:
                price = max(self.input_text, self.input_audio)
            case Kind.OUTPUT_TEXT | Kind.THOUGHTS:
                price = self.output_text
            case Kind.OUTPUT_AUDIO:
                price = self.output_audio
            case Kind.OUTPUT_OTHER:
                price = max(self.output_text, self.output_audio)
        return units * price / _PRICED


@dataclass(frozen=True)
class Spending:
    """Where a day stands: what it took, and the conversations under way, each of which may
    take more."""

    spent: Decimal
    under_way: int


@dataclass(frozen=True)
class Budget:
    """What a day may take: ``daily``, of which each conversation under way holds ``hold``,
    what one of its turns takes at most. While each turn does, the day takes no more than
    ``daily``, however many conversations there are, in however many processes. A day is that
    of ``zone``, and each model's prices are by its name."""

    daily: Decimal
    hold: Decimal
    zone: ZoneInfo
    prices: Mapping[str, Prices]

    def day(self, now: datetime) -> date:
        return now.astimezone(self.zone).date()

    def admits(self, spending: Spending) -> bool:
        """Whether there is room for one conversation more."""
        return spending.spent + (spending.under_way + 1) * self.hold <= self.daily

    def exceeded(self, spending: Spending) -> bool:
        """Whether the conversations under way are more than there is room for, so that the one
        that asks is to end."""
        return spending.spent + spending.under_way * self.hold > self.daily

    def left(self, spending: Spending) -> Decimal:
        return max(Decimal(0), self.daily - spending.spent)

    def wait(self, spending: Spending, now: datetime) -> int | None:
        """The seconds until a conversation can open, when none can: to the next day, or None
        when those under way hold what is left, and may leave it as they end."""
        if spending.spent + self.hold <= self.daily:
            return None
        tomorrow = datetime.combine(self.day(now) + timedelta(days=1), time(), self.zone)
        return math.ceil((tomorrow.astimezone(UTC) - now).total_seconds())

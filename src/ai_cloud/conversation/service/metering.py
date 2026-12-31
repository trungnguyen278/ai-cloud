# SPDX-License-Identifier: MIT
"""What the conversations take of their models, counted against the day's budget
(docs/decisions/0034-metering-and-the-daily-budget.md): what each use adds to the day, and
whether the conversation goes on."""

import asyncio
import logging
from collections import Counter
from collections.abc import Collection
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from ai_cloud.conversation.domain.budget import Budget, Kind, Line, Prices, Spending, Use
from ai_cloud.conversation.ports import Store
from ai_cloud.conversation.settings import ConversationSettings

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


def budget_of(settings: ConversationSettings) -> Budget:
    """The budget that ``settings`` gives, in decimals, which add up."""
    return Budget(
        daily=_decimal(settings.budget.daily),
        hold=_decimal(settings.budget.hold),
        zone=ZoneInfo(settings.budget.zone),
        prices={
            model: Prices(
                input_text=_decimal(price.input_text),
                input_audio=_decimal(price.input_audio),
                output_text=_decimal(price.output_text),
                output_audio=_decimal(price.output_audio),
            )
            for model, price in settings.prices.items()
        },
    )


def _decimal(value: float) -> Decimal:
    """``value`` as the configuration writes it."""
    return Decimal(str(value))


def dollars(amount: Decimal) -> str:
    return f"{amount:.4f}"


def standing(budget: Budget, day: date, spending: Spending) -> dict[str, Any]:
    """What a log says of the budget, once ``day`` stands at ``spending``."""
    return {
        "day": day.isoformat(),
        "spent": dollars(spending.spent),
        "left": dollars(budget.left(spending)),
        "daily": dollars(budget.daily),
        "conversations": spending.under_way,
    }


class Meter:
    """Adds what one conversation takes of its models to the day, as its engine tells it, and
    says when the day has no room for it any more. A use that cannot be written waits for the
    next, or for the conversation's end: no more than a hold's worth, past which the conversation
    fails, so that a day is never spent unseen."""

    def __init__(self, budget: Budget, store: Store) -> None:
        self._budget = budget
        self._store = store
        # What was told, and is not in the store: units by provider, model, kind and whether they
        # are an estimate.
        self._unwritten: Counter[tuple[str, str, Kind, bool]] = Counter()
        self._told = asyncio.Event()
        self._writing = asyncio.Lock()
        # The last turn's count, which goes on though its conversation ends.
        self._counting: asyncio.Task[None] | None = None
        # The day as its last write left it, once it made one.
        self._stands: tuple[date, Spending] | None = None

    def used(self, use: Use) -> None:
        """The conversation took ``use``."""
        for kind, units in use.units.items():
            self._unwritten[use.provider, use.model, kind, use.estimated] += units
        self._told.set()

    async def spent(self) -> None:
        """Write each use as it is told, until the day has no room for the conversation's next
        turn: then return."""
        while True:
            await self._told.wait()
            self._told.clear()
            try:
                # Whole, though the conversation ends meanwhile: a write cut at its COMMIT may
                # have been made, and would be made twice.
                self._counting = asyncio.create_task(self._write())
                await asyncio.shield(self._counting)
            except Exception:
                if sum(line.cost for line in self._lines()) > self._budget.hold:
                    raise
                log.warning(
                    "the use of a conversation's models waits to be recorded", exc_info=True
                )
                continue
            if self._stands is None:
                # Nothing was written yet: a count of no tokens is no line.
                continue
            day, spending = self._stands
            if self._budget.exceeded(spending):
                log.warning(
                    "the day's budget is spent: a conversation ends for it",
                    extra=standing(self._budget, day, spending),
                )
                return

    async def settle(self, within: float) -> None:
        """Write what is left, once the conversation ended and its engine told its last, and tell
        the log how the day stands. What the store does not keep ``within`` as many seconds, or
        before this is cancelled, goes to the log, while the conversation's process still runs."""
        try:
            async with asyncio.timeout(within):
                await self._write()
        except (Exception, asyncio.CancelledError) as error:
            if self._counting is not None:
                # Given up on too, or it could still keep what is told here as lost.
                self._counting.cancel()
            # The operator's to add, in place of the store.
            log.exception(
                "the use of a conversation's models was not recorded",
                extra={"lost": _summary(self._lines())},
            )
            if isinstance(error, asyncio.CancelledError):
                raise
        if self._stands is not None:
            day, spending = self._stands
            log.info("the day's use of the models", extra=standing(self._budget, day, spending))

    async def _write(self) -> None:
        async with self._writing:
            lines, taken = self._lines(), self._unwritten.copy()
            if not lines:
                return
            day = self._budget.day(now())
            async with self._store.transaction() as store:
                await store.hold_budget()
                await store.record(day, lines)
                spending = await store.spending(day)
            self._unwritten -= taken
            self._stands = day, spending

    def _lines(self) -> list[Line]:
        """What is not in the store, at its prices."""
        return [
            Line(
                provider,
                model,
                kind,
                units,
                self._budget.prices[model].cost(kind, units),
                estimated,
            )
            for (provider, model, kind, estimated), units in self._unwritten.items()
            if units > 0
        ]


async def todays_use(settings: ConversationSettings, store: Store) -> str:
    """The day's use of the models so far, for who runs the cloud to read."""
    budget = budget_of(settings)
    day = budget.day(now())
    async with store.transaction() as transaction:
        spending, lines = await transaction.spending(day), await transaction.lines(day)
    return (
        f"the day of {day.isoformat()}, {budget.zone.key}: ${dollars(spending.spent)} of "
        f"${dollars(budget.daily)}, ${dollars(budget.left(spending))} left; "
        f"{_summary(lines) or 'no model was used'}"
    )


def _summary(lines: Collection[Line]) -> str:
    return ", ".join(
        f"{line.model} {line.kind.value} {line.units}{' estimated' if line.estimated else ''}"
        for line in lines
    )

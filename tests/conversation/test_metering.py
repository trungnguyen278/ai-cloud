# SPDX-License-Identifier: MIT
"""What the conversations take of their models, and the day's budget
(docs/decisions/0034-metering-and-the-daily-budget.md): when a day begins, what is left of it,
what each kind costs, and the store that each process adds to. What a conversation does with
them is in tests/conversation/test_agent.py, and an opening in test_conversations.py."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from app_api import Cloud
from conversation_rows import added, zone_of_another_day

from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.domain.budget import Budget, Kind, Line, Prices, Spending, Use
from ai_cloud.conversation.service.metering import Meter, budget_of
from ai_cloud.shared.database import create_engine

DAY = date(2026, 12, 30)


def budget(daily: str = "1", hold: str = "0.1") -> Budget:
    return Budget(Decimal(daily), Decimal(hold), ZoneInfo("America/Los_Angeles"), {})


def standing(spent: str, under_way: int = 0) -> Spending:
    return Spending(Decimal(spent), under_way)


# The day.


@pytest.mark.parametrize(
    ("now", "day", "wait"),
    [
        # Midnight in Los Angeles is 08:00 UTC in winter, and 07:00 in summer.
        (datetime(2026, 12, 30, 8, 0, tzinfo=UTC), date(2026, 12, 30), 24 * 3600),
        (datetime(2026, 12, 30, 7, 59, 59, 999000, tzinfo=UTC), date(2026, 12, 29), 1),
        (datetime(2026, 7, 1, 7, 0, tzinfo=UTC), date(2026, 7, 1), 24 * 3600),
        # The day on which its clocks go forward lasts 23 hours, and back, 25.
        (datetime(2026, 3, 8, 8, 0, tzinfo=UTC), date(2026, 3, 8), 23 * 3600),
        (datetime(2026, 11, 1, 7, 0, tzinfo=UTC), date(2026, 11, 1), 25 * 3600),
    ],
)
def test_a_day_is_that_of_its_zone_whatever_its_length(now: datetime, day: date, wait: int) -> None:
    assert budget().day(now) == day
    assert budget().wait(standing("1"), now) == wait


# The room that is left.


@pytest.mark.parametrize(
    ("spent", "under_way", "admits", "exceeded"),
    [
        ("0", 0, True, False),
        ("0", 9, True, False),  # the tenth, of a day that ten may hold
        ("0", 10, False, False),
        ("0", 11, False, True),
        ("0.5", 4, True, False),
        ("0.5", 5, False, False),
        ("0.500001", 5, False, True),
        ("0.9", 0, True, False),
        ("0.900001", 0, False, False),
        ("0.900001", 1, False, True),
        ("7", 0, False, True),
    ],
)
def test_each_conversation_under_way_holds_what_a_turn_may_take(
    spent: str, under_way: int, admits: bool, exceeded: bool
) -> None:
    day = standing(spent, under_way)
    assert (budget().admits(day), budget().exceeded(day)) == (admits, exceeded)


def test_what_is_left_is_never_less_than_nothing() -> None:
    assert budget().left(standing("0.25", 3)) == Decimal("0.75")
    assert budget().left(standing("1.05")) == 0


def test_the_next_day_is_when_to_ask_again_only_if_no_end_can_make_room() -> None:
    now = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)
    assert budget().wait(standing("0.9", 1), now) is None
    assert budget().wait(standing("0.900001", 1), now) == 12 * 3600


# What it costs.


@pytest.mark.parametrize(
    ("kind", "dollars"),
    [
        (Kind.INPUT_TEXT, "0.75"),
        (Kind.INPUT_AUDIO, "3"),
        # Neither text nor sound, or not said which: the dearer.
        (Kind.INPUT_OTHER, "3"),
        (Kind.OUTPUT_TEXT, "4.5"),
        (Kind.THOUGHTS, "4.5"),
        (Kind.OUTPUT_AUDIO, "12"),
        (Kind.OUTPUT_OTHER, "12"),
    ],
)
def test_each_kind_costs_what_the_configuration_says(
    make_settings: Any, kind: Kind, dollars: str
) -> None:
    """Google's prices of gemini-4-live for a million tokens, to the last digit: decimals, of
    which ten times a tenth are one."""
    prices = budget_of(make_settings().conversation).prices["gemini-4-live"]
    assert prices.cost(kind, 1_000_000) == Decimal(dollars)
    assert prices.cost(kind, 1) == Decimal(dollars) / 1_000_000


def test_what_is_told_as_neither_costs_the_dearer_whichever_it_is() -> None:
    prices = Prices(*(Decimal(each) for each in (5, 2, 9, 7)))
    assert prices.cost(Kind.INPUT_OTHER, 1_000_000) == 5
    assert prices.cost(Kind.OUTPUT_OTHER, 1_000_000) == 9


# The store.


@pytest.fixture
async def stores(cloud: Cloud) -> AsyncIterator[list[PostgresStore]]:
    """As two processes have them."""
    engines = [
        create_engine(cloud.database, cloud.settings.database, "ai-cloud tests") for _ in range(2)
    ]
    try:
        yield [PostgresStore(engine) for engine in engines]
    finally:
        for engine in engines:
            await engine.dispose()


def line(
    units: int,
    dollars: str,
    kind: Kind = Kind.INPUT_AUDIO,
    model: str = "live",
    estimated: bool = False,
) -> Line:
    return Line("google", model, kind, units, Decimal(dollars), estimated)


@pytest.mark.anyio
async def test_a_day_adds_up_by_model_and_kind(stores: list[PostgresStore]) -> None:
    store, _ = stores
    async with store.transaction() as day:
        assert await day.spending(DAY) == Spending(Decimal(0), 0)
        assert await day.lines(DAY) == []
        await day.record(DAY, [line(3, "0.1"), line(5, "0.02", Kind.OUTPUT_AUDIO)])
    async with store.transaction() as day:
        await day.record(DAY, [line(4, "0.2"), line(1, "0.0000001", model="hearing")])
        await day.record(date(2026, 12, 31), [line(9, "9")])
    async with store.transaction() as day:
        assert await day.lines(DAY) == [
            line(1, "0.0000001", model="hearing"),
            line(7, "0.3"),
            line(5, "0.02", Kind.OUTPUT_AUDIO),
        ]
        assert (await day.spending(DAY)).spent == Decimal("0.3200001")


@pytest.mark.anyio
async def test_a_day_keeps_what_was_estimated_apart_and_spends_it_too(
    stores: list[PostgresStore],
) -> None:
    """So that the rest can be held against the provider's own figures."""
    store, _ = stores
    for _ in range(2):
        async with store.transaction() as day:
            await day.record(DAY, [line(5, "0.2", estimated=True), line(3, "0.1")])
    async with store.transaction() as day:
        assert await day.lines(DAY) == [line(6, "0.2"), line(10, "0.4", estimated=True)]
        assert (await day.spending(DAY)).spent == Decimal("0.6")


@pytest.mark.anyio
async def test_the_conversations_under_way_are_those_that_have_not_ended(
    stores: list[PostgresStore],
) -> None:
    store, _ = stores
    first, _ = await added(store), await added(store)
    async with store.transaction() as day:
        assert (await day.spending(DAY)).under_way == 2
        assert await day.end(first.id, "idle", datetime.now(UTC))
        assert (await day.spending(DAY)).under_way == 1


@pytest.mark.anyio
async def test_the_budget_is_one_process_s_at_a_time(stores: list[PostgresStore]) -> None:
    """The second reads what the first wrote, once it has let go of it."""
    first, second = stores
    begun = asyncio.Event()

    async def after() -> Spending:
        async with second.transaction() as day:
            begun.set()
            await day.hold_budget()
            return await day.spending(DAY)

    async with first.transaction() as day:
        await day.hold_budget()
        waiting = asyncio.create_task(after())
        await begun.wait()
        await asyncio.sleep(0.2)
        assert not waiting.done()
        await day.record(DAY, [line(1, "0.5")])
    assert (await asyncio.wait_for(waiting, 5)).spent == Decimal("0.5")


@pytest.mark.anyio
async def test_a_use_is_counted_once_though_its_conversation_stops_as_it_is_written(
    make_settings: Any, stores: list[PostgresStore]
) -> None:
    """The write goes on, and what settles the conversation waits for it."""
    store, other = stores
    settings = make_settings(conversation={"budget": {"zone": zone_of_another_day()}})
    shared = budget_of(settings.conversation)
    meter = Meter(shared, store)
    async with other.transaction() as day:
        await day.hold_budget()
        meter.used(Use("google", "gemini-4-live", {Kind.INPUT_AUDIO: 1000}))
        spending = asyncio.create_task(meter.spent())
        await asyncio.sleep(0.2)
        spending.cancel()
        settling = asyncio.create_task(meter.settle(5))
        await asyncio.sleep(0.2)
        assert not settling.done()
    await asyncio.wait_for(settling, 5)
    async with store.transaction() as day:
        [heard] = await day.lines(shared.day(datetime.now(UTC)))
    assert (heard.units, heard.cost) == (1000, Decimal("0.003"))


@pytest.mark.anyio
async def test_conversations_in_several_processes_add_to_one_day(
    make_settings: Any, stores: list[PostgresStore]
) -> None:
    """Each its turns, at once: none is lost, and the day costs what they do."""
    settings = make_settings(conversation={"budget": {"zone": zone_of_another_day()}})
    shared = budget_of(settings.conversation)
    meters = [Meter(shared, store) for store in stores for _ in range(4)]
    for meter in meters:
        meter.used(Use("google", "gemini-4-live", {Kind.INPUT_AUDIO: 1000, Kind.OUTPUT_AUDIO: 100}))
    await asyncio.gather(*(meter.settle(5) for meter in meters))
    async with stores[0].transaction() as day:
        [heard, said] = await day.lines(shared.day(datetime.now(UTC)))
    assert (heard.kind, heard.units, heard.cost) == (Kind.INPUT_AUDIO, 8000, Decimal("0.024"))
    assert (said.kind, said.units, said.cost) == (Kind.OUTPUT_AUDIO, 800, Decimal("0.0096"))

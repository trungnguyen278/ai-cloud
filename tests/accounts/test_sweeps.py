# SPDX-License-Identifier: MIT
"""The worker's sweeps of the accounts' data (docs/decisions/0016-sweeps.md): what is past its
time goes, whatever account or home it is of, a batch at a time, and nothing else does; a sweep
skips what a request holds, without waiting for it."""

import asyncio
import uuid

import pytest
from app_api import Cloud

from ai_cloud.accounts.api import sweeps
from ai_cloud.shared.database import create_engine

pytestmark = pytest.mark.anyio

OLDER = "{column} = {column} - make_interval(secs => :seconds)"


async def swept(cloud: Cloud, name: str, limit: int = 1000) -> int:
    """What the accounts' sweep ``name`` removes in one batch of ``limit``."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        everything = sweeps(cloud.settings.accounts, cloud.settings.app_api, engine)
        [sweep] = [each for each in everything if each.name == name]
        return await sweep.remove(limit)
    finally:
        await engine.dispose()


async def unused(cloud: Cloud, label: str, seconds: int) -> None:
    """Make the sessions labelled ``label`` look unused for ``seconds`` more."""
    await cloud.sql(
        f"UPDATE accounts.sessions SET {OLDER.format(column='last_use_time')} WHERE label = :label",
        seconds=seconds,
        label=label,
    )


async def test_the_sessions_left_unused_end_whatever_their_account(cloud) -> None:
    idle = cloud.settings.accounts.refresh_idle
    await cloud.sign_in("linh@example.com", "Linh", label="Unused")
    await cloud.sign_in("an@example.com", "An", label="Unused")
    used = await cloud.sign_in("linh@example.com", "Linh", label="Used")
    await unused(cloud, "Unused", idle + 1)
    await unused(cloud, "Used", idle - 60)
    assert await swept(cloud, "accounts.idle_sessions") == 2
    # Run again, it finds nothing more.
    assert await swept(cloud, "accounts.idle_sessions") == 0
    assert [row.label for row in await cloud.sql("SELECT label FROM accounts.sessions")] == ["Used"]
    # Their refresh tokens went with them, and the session used within refresh_idle refreshes.
    [[sessions]] = await cloud.sql("SELECT count(DISTINCT session_id) FROM accounts.refresh_tokens")
    assert sessions == 1
    assert (await cloud.refresh(used["refresh_token"])).status_code == 200


async def test_a_sweep_removes_a_batch_at_a_time(cloud) -> None:
    for each in range(3):
        await cloud.sign_in(f"person{each}@example.com", "Lan", label="Unused")
    await unused(cloud, "Unused", cloud.settings.accounts.refresh_idle + 1)
    found = [await swept(cloud, "accounts.idle_sessions", limit=2) for _ in range(3)]
    assert found == [2, 1, 0]


@pytest.mark.parametrize(
    "lock",
    [
        # As a refresh holds its session until it ends.
        "FOR UPDATE",
        # The weakest lock, which a foreign key's check takes on the row that its new row refers
        # to, such as a new refresh token's session: it blocks a DELETE, but of a SELECT's locks
        # only FOR UPDATE (PostgreSQL 18, Explicit Locking, Row-Level Locks), which the sweep
        # takes to skip it.
        "FOR KEY SHARE",
    ],
)
async def test_a_sweep_skips_what_a_request_holds_without_waiting(cloud, lock: str) -> None:
    await cloud.sign_in("linh@example.com", "Linh", label="Held")
    await cloud.sign_in("an@example.com", "An", label="Free")
    for label in ("Held", "Free"):
        await unused(cloud, label, cloud.settings.accounts.refresh_idle + 1)
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.connect() as holding:
            await holding.exec_driver_sql(
                f"SELECT id FROM accounts.sessions WHERE label = 'Held' {lock}"
            )
            assert await asyncio.wait_for(swept(cloud, "accounts.idle_sessions"), 5) == 1
            await holding.rollback()
    finally:
        await engine.dispose()
    # The next run finds what was held.
    assert [row.label for row in await cloud.sql("SELECT label FROM accounts.sessions")] == ["Held"]
    assert await swept(cloud, "accounts.idle_sessions") == 1


async def test_the_invitations_past_their_time_go_used_or_not(cloud) -> None:
    family = await cloud.family()  # whose admin and member joined with invitations
    elsewhere = await cloud.create_home(family.outsider, name="Nhà Bảo")
    await cloud.invite(family.owner, family.home)
    await cloud.invite(family.outsider, elsewhere)
    kept = await cloud.invite(family.owner, family.home)
    await cloud.sql(
        "UPDATE accounts.invitations SET expire_time = now() WHERE id <> :kept",
        kept=uuid.UUID(kept["id"]),
    )
    assert await swept(cloud, "accounts.expired_invitations") == 4
    assert await swept(cloud, "accounts.expired_invitations") == 0
    [[left]] = await cloud.sql("SELECT id FROM accounts.invitations")
    assert left == uuid.UUID(kept["id"])
    # The one within its time still brings a person in.
    joining = await cloud.sign_in("lan@example.com", "Lan")
    assert (await cloud.accept(joining, kept["code"])).status_code == 201


async def test_the_first_answers_past_their_retention_go(cloud) -> None:
    linh = await cloud.sign_in("linh@example.com", "Linh")
    an = await cloud.sign_in("an@example.com", "An")
    await cloud.create_home(linh)
    await cloud.create_home(an)
    kept = await cloud.create_home(linh, name="Nhà mới")
    retention = cloud.settings.app_api.idempotency_retention
    for which, seconds in (("<>", retention + 1), ("=", retention - 60)):
        await cloud.sql(
            f"UPDATE accounts.idempotency_keys SET {OLDER.format(column='create_time')}"
            f" WHERE member_id {which} :kept",
            seconds=seconds,
            kept=uuid.UUID(kept["member_id"]),
        )
    # The one kept a minute short of its retention stays.
    assert await swept(cloud, "accounts.first_answers") == 2
    assert await swept(cloud, "accounts.first_answers") == 0
    [[left]] = await cloud.sql("SELECT member_id FROM accounts.idempotency_keys")
    assert left == uuid.UUID(kept["member_id"])

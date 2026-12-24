# SPDX-License-Identifier: MIT
"""What the accounts tell the other modules: who left a home, which home and which account
went, and which session of an app ended, each in the transaction of its change
(docs/decisions/0009-domain-events.md, decision 8, as docs/decisions/0022-drop-in-records.md
amends it)."""

import uuid
from typing import Any
from uuid import UUID

import pytest
from app_api import Cloud, bearer, conforms, oauth_error, problem
from events_module import stream

from ai_cloud.accounts.api import (
    OUTBOX,
    AccountDeleted,
    HomeDeleted,
    MemberRemoved,
    SessionEnded,
    sweeps,
)
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events.relay import Relay
from ai_cloud.shared.events.streams import RedisEventQueue
from ai_cloud.shared.redis import create_redis

pytestmark = pytest.mark.anyio


async def delete_account(cloud: Cloud, tokens: dict[str, Any], email: str) -> Any:
    return await cloud.http.post(
        "/app/v1/account:delete",
        json={"id_token": await cloud.id_token(email)},
        headers=bearer(tokens),
    )


async def test_removing_a_person_tells_who_left_which_home(cloud) -> None:
    family = await cloud.family()
    for person in ("member", "profile"):
        removed = await cloud.http.delete(
            f"{family.path}/members/{family.ids[person]}", headers=bearer(family.owner)
        )
        assert removed.status_code == 204
    member = await cloud.account(family.member)
    assert await cloud.events() == [
        (
            MemberRemoved.TYPE,
            {
                "home_id": family.home["id"],
                "member_id": family.ids["member"],
                "account_id": member["id"],
            },
        ),
        # A profile has no account.
        (
            MemberRemoved.TYPE,
            {"home_id": family.home["id"], "member_id": family.ids["profile"], "account_id": None},
        ),
    ]


async def test_leaving_tells_it_too(cloud) -> None:
    family = await cloud.family()
    left = await cloud.http.delete(
        f"{family.path}/members/{family.ids['second']}", headers=bearer(family.second)
    )
    assert left.status_code == 204
    [(kind, data)] = await cloud.events()
    assert (kind, data["member_id"]) == (MemberRemoved.TYPE, family.ids["second"])


async def test_deleting_a_home_tells_which_home(cloud) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    await cloud.add_profile(tokens, home)
    deleted = await cloud.http.post(
        f"/app/v1/homes/{home['id']}:delete",
        json={"id_token": await cloud.id_token()},
        headers=bearer(tokens),
    )
    assert deleted.status_code == 204, deleted.text
    # No event for each of the people it held: the home's says it.
    assert await cloud.events() == [(HomeDeleted.TYPE, {"home_id": home["id"]})]


async def test_deleting_an_account_tells_of_each_home_then_of_the_account(cloud) -> None:
    family = await cloud.family()
    own = await cloud.create_home(family.member, name="Nhà Minh")
    account = await cloud.account(family.member)
    response = await delete_account(cloud, family.member, "minh@example.com")
    assert response.status_code == 204, response.text
    assert await cloud.events() == [
        (
            MemberRemoved.TYPE,
            {
                "home_id": family.home["id"],
                "member_id": family.ids["member"],
                "account_id": account["id"],
            },
        ),
        (HomeDeleted.TYPE, {"home_id": own["id"]}),
        (AccountDeleted.TYPE, {"account_id": account["id"]}),
    ]


async def test_a_refused_deletion_tells_nothing(cloud) -> None:
    family = await cloud.family()
    own = await cloud.create_home(family.member, name="Nhà Minh")
    await cloud.join(family.outsider, own, family.member)
    response = await delete_account(cloud, family.member, "minh@example.com")
    problem(response, 409, "owns_home_with_members")
    # Leaving the first home had written its event, which went with the rest.
    assert await cloud.events() == []
    assert len(await cloud.members(family.owner, family.home)) == 4


@pytest.mark.parametrize(
    "event",
    [
        MemberRemoved(uuid.uuid7(), uuid.uuid7(), uuid.uuid7()),
        MemberRemoved(uuid.uuid7(), uuid.uuid7(), None),
        HomeDeleted(uuid.uuid7()),
        AccountDeleted(uuid.uuid7()),
        SessionEnded(uuid.uuid7(), uuid.uuid7()),
    ],
)
def test_a_consumer_reads_an_event_as_it_was_written(event: Any) -> None:
    assert type(event).from_data(event.data()) == event


def test_each_event_s_subject_is_the_thing_that_it_is_about() -> None:
    """Its identifier (docs/decisions/0009-domain-events.md): the person who left, the home,
    the account, the session."""
    home, member, account, session = (uuid.uuid7() for _ in range(4))
    events = [
        MemberRemoved(home, member, account),
        HomeDeleted(home),
        AccountDeleted(account),
        SessionEnded(session, account),
    ]
    assert [event.subject for event in events] == [
        str(member),
        str(home),
        str(account),
        str(session),
    ]


# The ends of sessions: each way a session ends tells it, and the account's deletion tells none,
# as the events of the homes it left say what went.


async def session_of(cloud: Cloud, label: str) -> tuple[str, str]:
    """The session labelled ``label``, and its account."""
    [row] = await cloud.sql(
        "SELECT id, account_id FROM accounts.sessions WHERE label = :label", label=label
    )
    return str(row.id), str(row.account_id)


async def ends_told(cloud: Cloud) -> list[tuple[str, str]]:
    """The sessions whose end the accounts told, with their accounts, in their order."""
    return [
        (data["session_id"], data["account_id"])
        for kind, data in await cloud.events()
        if kind == SessionEnded.TYPE
    ]


async def unused(cloud: Cloud, label: str) -> None:
    """Make the session labelled ``label`` look unused for longer than refresh_idle."""
    await cloud.sql(
        "UPDATE accounts.sessions SET last_use_time = last_use_time - make_interval(secs => :s)"
        " WHERE label = :label",
        s=cloud.settings.accounts.refresh_idle + 1,
        label=label,
    )


async def test_signing_out_tells_the_session_s_end(cloud) -> None:
    """With the refresh token, and with the access token, whose session is the account's."""
    tokens = await cloud.sign_in(label="Refresh")
    other = await cloud.sign_in(label="Access")
    refresh, access = await session_of(cloud, "Refresh"), await session_of(cloud, "Access")
    assert (await cloud.revoke(tokens["refresh_token"])).status_code == 200
    assert (await cloud.revoke(other["access_token"])).status_code == 200
    assert await ends_told(cloud) == [refresh, access]
    # Revoking again ends nothing more, and tells nothing.
    assert (await cloud.revoke(tokens["refresh_token"])).status_code == 200
    assert (await cloud.revoke(other["access_token"])).status_code == 200
    assert await ends_told(cloud) == [refresh, access]


async def test_ending_sessions_from_another_tells_each_end(cloud) -> None:
    here = await cloud.sign_in(label="Here")
    for label in ("There", "Elsewhere", "Further"):
        await cloud.sign_in(label=label)
    await cloud.sign_in("someone.else@example.com", label="Theirs")
    there = await session_of(cloud, "There")
    response = await cloud.http.delete(f"/app/v1/account/sessions/{there[0]}", headers=bearer(here))
    assert response.status_code == 204, response.text
    assert await ends_told(cloud) == [there]
    others = [await session_of(cloud, label) for label in ("Elsewhere", "Further")]
    response = await cloud.http.post("/app/v1/account/sessions:deleteOthers", headers=bearer(here))
    assert response.status_code == 204, response.text
    told = await ends_told(cloud)
    assert (told[0], sorted(told[1:])) == (there, sorted(others))


async def test_a_session_ended_on_refreshing_tells_it(cloud) -> None:
    """Its refresh token used twice, or the session left unused too long."""
    first = await cloud.sign_in(label="Twice")
    idle = await cloud.sign_in(label="Idle")
    told = [await session_of(cloud, "Twice"), await session_of(cloud, "Idle")]
    second = conforms(await cloud.refresh(first["refresh_token"]), "token_response")
    conforms(await cloud.refresh(second["refresh_token"]), "token_response")
    assert await ends_told(cloud) == []
    assert "twice" in oauth_error(await cloud.refresh(first["refresh_token"]), "invalid_grant")
    await unused(cloud, "Idle")
    assert "unused" in oauth_error(await cloud.refresh(idle["refresh_token"]), "invalid_grant")
    assert await ends_told(cloud) == told


async def test_the_sessions_left_unused_tell_their_ends(cloud) -> None:
    """Those that a sign-in forgets, and those that the worker sweeps."""
    for label in ("Forgotten", "Swept"):
        await cloud.sign_in(label=label)
    await cloud.sign_in("someone.else@example.com", label="Kept")
    forgotten, swept = await session_of(cloud, "Forgotten"), await session_of(cloud, "Swept")
    await unused(cloud, "Forgotten")
    await cloud.sign_in(label="Next")
    assert await ends_told(cloud) == [forgotten]
    await unused(cloud, "Swept")
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        everything = sweeps(cloud.settings.accounts, cloud.settings.app_api, engine)
        [sweep] = [each for each in everything if each.name == "accounts.idle_sessions"]
        assert await sweep.remove(1000) == 1
    finally:
        await engine.dispose()
    assert await ends_told(cloud) == [forgotten, swept]


async def test_a_deleted_account_s_sessions_tell_no_end(cloud) -> None:
    """The events of the homes it left, and of the account, say what went with it."""
    tokens = await cloud.sign_in(label="Deleting")
    await cloud.sign_in(label="Another")
    response = await delete_account(cloud, tokens, "linh@example.com")
    assert response.status_code == 204, response.text
    assert await cloud.sql("SELECT id FROM accounts.sessions") == []
    assert await ends_told(cloud) == []


async def test_the_events_reach_the_accounts_stream(cloud) -> None:
    tokens = await cloud.sign_in()
    home = await cloud.create_home(tokens)
    deleted = await cloud.http.post(
        f"/app/v1/homes/{home['id']}:delete",
        json={"id_token": await cloud.id_token()},
        headers=bearer(tokens),
    )
    assert deleted.status_code == 204, deleted.text
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    redis = create_redis(cloud.redis_url, cloud.settings.redis)
    try:
        relay = Relay(engine, RedisEventQueue(redis), [OUTBOX], cloud.settings.events)
        while await relay.relay():
            pass
        [(_, event)] = await stream(redis, OUTBOX.stream)
    finally:
        await redis.aclose()
        await engine.dispose()
    assert (event.source, event.type, event.subject) == ("/accounts", HomeDeleted.TYPE, home["id"])
    assert HomeDeleted.from_data(event.data) == HomeDeleted(UUID(home["id"]))

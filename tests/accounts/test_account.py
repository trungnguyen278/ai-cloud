# SPDX-License-Identifier: MIT
"""The account: reading it, changing it, its identities, and deleting it (the app API,
The account)."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from app_api import BREAKING_NAMES, Cloud, bearer, conforms, problem, spaced
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ai_cloud.accounts.adapters import development
from ai_cloud.accounts.domain.model import MAX_IDENTITIES
from ai_cloud.shared.database import create_engine

pytestmark = pytest.mark.anyio


async def test_changing_the_account(cloud) -> None:
    tokens = await cloud.sign_in()
    response = await cloud.http.patch(
        "/app/v1/account",
        json={"display_name": "Linh Nguyễn", "languages": ["vi", "en"]},
        headers=bearer(tokens),
    )
    account = conforms(response, "account")
    assert account["display_name"] == "Linh Nguyễn"
    assert account["languages"] == ["vi", "en"]
    assert account["etag"] == 'W/"2"'
    assert await cloud.account(tokens) == account
    # One field leaves the other as it is.
    response = await cloud.http.patch(
        "/app/v1/account", json={"languages": []}, headers=bearer(tokens)
    )
    assert conforms(response, "account")["display_name"] == "Linh Nguyễn"
    assert response.json()["languages"] == []


async def test_if_match_changes_only_what_was_read(cloud) -> None:
    tokens = await cloud.sign_in()
    read = await cloud.account(tokens)
    first = await cloud.http.patch(
        "/app/v1/account",
        json={"languages": ["vi"]},
        headers={**bearer(tokens), "If-Match": read["etag"]},
    )
    assert first.status_code == 200
    stale = await cloud.http.patch(
        "/app/v1/account",
        json={"languages": ["en"]},
        headers={**bearer(tokens), "If-Match": read["etag"]},
    )
    problem(stale, 412)
    assert (await cloud.account(tokens))["languages"] == ["vi"]
    anything = await cloud.http.patch(
        "/app/v1/account", json={"languages": ["en"]}, headers={**bearer(tokens), "If-Match": "*"}
    )
    assert anything.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"display_name": ""},
        {"display_name": "x" * 101},
        {"display_name": "Linh\nNguyễn"},
        *({"display_name": name} for name in BREAKING_NAMES),
        {"languages": "vi"},
        {"languages": ["vi", "vi"]},
        {"languages": ["not a tag"]},
        {"languages": ["vi\n"]},
        {"languages": [f"l{n}" for n in range(11)]},
    ],
)
async def test_a_change_is_checked(cloud, body: dict) -> None:
    tokens = await cloud.sign_in()
    problem(await cloud.http.patch("/app/v1/account", json=body, headers=bearer(tokens)), 400)
    assert (await cloud.account(tokens))["etag"] == 'W/"1"'


async def test_a_change_is_json(cloud) -> None:
    tokens = await cloud.sign_in()
    headers = bearer(tokens)
    form = await cloud.http.patch("/app/v1/account", data={"languages": "vi"}, headers=headers)
    problem(form, 415)
    broken = await cloud.http.patch(
        "/app/v1/account",
        content=b"{not json",
        headers={**headers, "Content-Type": "application/json"},
    )
    problem(broken, 400)


async def test_a_lone_surrogate_is_no_text(cloud) -> None:
    tokens = await cloud.sign_in()
    broken = await cloud.http.patch(
        "/app/v1/account",
        content=b'{"display_name": "Linh\\ud800"}',
        headers={**bearer(tokens), "Content-Type": "application/json"},
    )
    problem(broken, 400)


# Why the cloud does not read a body, as its problem says (ai-platform's ADR-0014).
UNHELD = "it holds U+0000 or a lone surrogate, which no side holds"


@pytest.mark.parametrize(
    ("body", "why"),
    [
        pytest.param(
            b"[" * 20_000 + b"]" * 20_000,
            "its arrays and objects nest deeper than the cloud reads",
            id="nested too deep",
        ),
        # Python reads this on every machine; the protocols do not (ADR-0014, decision 3).
        pytest.param(
            b"[" * 65 + b"]" * 65,
            "its arrays and objects nest deeper than the cloud reads",
            id="nested past the protocols' depth",
        ),
        # Python's reader would keep the last, and drop the first unread.
        pytest.param(
            b'{"display_name": "Linh\\u0000", "display_name": "Linh"}',
            "an object repeats a name",
            id="a repeated name",
        ),
        pytest.param(
            b'{"display_name": 1e400}', "a number is past a double's range", id="past a double"
        ),
        # PostgreSQL's text holds no U+0000: the body is refused before it is kept.
        pytest.param(b'{"display_name": "Linh\\u0000"}', UNHELD, id="U+0000"),
        pytest.param(b'{"display_name\\u0000": "Linh"}', UNHELD, id="U+0000 in a name"),
        pytest.param(b'{"display_name": "Linh\xff"}', "it is not UTF-8", id="no UTF-8"),
        pytest.param(b'{"display_name": "Linh"', "it is not JSON", id="no JSON"),
    ],
)
async def test_json_the_cloud_cannot_read_is_refused(cloud, body: bytes, why: str) -> None:
    tokens = await cloud.sign_in()
    broken = await cloud.http.patch(
        "/app/v1/account",
        content=body,
        headers={**bearer(tokens), "Content-Type": "application/json"},
    )
    assert problem(broken, 400)["detail"] == f"the body is not JSON that the cloud reads: {why}"


async def link(
    cloud, tokens: dict[str, Any], email: str, account_id_token: str = ""
) -> httpx2.Response:
    """Link the identity ``email`` names, with a fresh sign-in of Linh's own by default."""
    body = {
        "id_token": await cloud.id_token(email),
        "account_id_token": account_id_token or await cloud.id_token("linh@example.com"),
    }
    return await cloud.http.post("/app/v1/account/identities", json=body, headers=bearer(tokens))


async def remove(cloud, tokens: dict[str, Any], identity_id: str, id_token: str) -> httpx2.Response:
    return await cloud.http.post(
        f"/app/v1/account/identities/{identity_id}:delete",
        json={"id_token": id_token},
        headers=bearer(tokens),
    )


async def issued_long_ago(cloud, monkeypatch: pytest.MonkeyPatch, email: str) -> str:
    """An ID token of ``email`` issued longer than ``recent_sign_in`` ago."""
    nonce = await cloud.nonce()
    then = time.time() - cloud.settings.accounts.recent_sign_in - 5
    monkeypatch.setattr(development, "time", SimpleNamespace(time=lambda: then))
    old = await cloud.id_token(email, nonce=nonce)
    monkeypatch.undo()
    return old


async def test_linking_another_identity(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    response = await link(cloud, tokens, "linh.work@example.com")
    assert response.status_code == 201, response.text
    identity = conforms(response, "identity")
    assert identity["email"] == "linh.work@example.com"
    account = await cloud.account(tokens)
    assert [i["id"] for i in account["identities"]][1] == identity["id"]
    assert account["etag"] == 'W/"2"'
    # The new identity signs in to the same account.
    other = await cloud.sign_in("linh.work@example.com")
    assert (await cloud.account(other))["id"] == account["id"]


async def test_an_identity_links_to_one_account(cloud) -> None:
    mine = await cloud.sign_in("linh@example.com")
    await cloud.sign_in("an@example.com")
    for email, code in (
        ("linh@example.com", "identity_linked"),
        ("an@example.com", "identity_taken"),
    ):
        problem(await link(cloud, mine, email), 409, code)
    assert len((await cloud.account(mine))["identities"]) == 1


async def test_linking_needs_a_good_id_token(cloud) -> None:
    tokens = await cloud.sign_in()
    response = await cloud.http.post(
        "/app/v1/account/identities",
        json={"id_token": "not.a.token", "account_id_token": await cloud.id_token()},
        headers=bearer(tokens),
    )
    problem(response, 403)
    used = await cloud.nonce()
    await cloud.exchange(await cloud.id_token("an@example.com", nonce=used))
    response = await cloud.http.post(
        "/app/v1/account/identities",
        json={
            "id_token": await cloud.id_token("bao@example.com", nonce=used),
            "account_id_token": await cloud.id_token(),
        },
        headers=bearer(tokens),
    )
    assert "nonce" in problem(response, 403)["detail"]


async def test_linking_needs_a_fresh_sign_in_with_one_of_its_identities(
    cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checked before the new identity is read: its ID token works once one passes."""
    tokens = await cloud.sign_in("linh@example.com")
    await cloud.sign_in("an@example.com")
    new = await cloud.id_token("linh.work@example.com")
    for account_id_token in (
        await issued_long_ago(cloud, monkeypatch, "linh@example.com"),
        await cloud.id_token("an@example.com"),
        await cloud.id_token("someone.new@example.com"),
        "not.a.token",
    ):
        response = await cloud.http.post(
            "/app/v1/account/identities",
            json={"id_token": new, "account_id_token": account_id_token},
            headers=bearer(tokens),
        )
        problem(response, 403, "recent_sign_in_required")
    assert (await cloud.account(tokens))["etag"] == 'W/"1"'
    response = await cloud.http.post(
        "/app/v1/account/identities",
        json={"id_token": new, "account_id_token": await cloud.id_token("linh@example.com")},
        headers=bearer(tokens),
    )
    assert response.status_code == 201, response.text


async def test_linking_needs_the_account_s_own_id_token(cloud) -> None:
    """An app of 1.15 sent none: it gets 400."""
    tokens = await cloud.sign_in()
    response = await cloud.http.post(
        "/app/v1/account/identities",
        json={"id_token": await cloud.id_token("linh.work@example.com")},
        headers=bearer(tokens),
    )
    problem(response, 400)


async def test_an_account_has_so_many_identities(make_cloud) -> None:
    # Each link takes two nonces: more than an address gets in a minute.
    cloud = await make_cloud(accounts={"nonce_rate": {"limit": 3 * MAX_IDENTITIES}})
    tokens = await cloud.sign_in("linh@example.com")
    for n in range(1, MAX_IDENTITIES):
        assert (await link(cloud, tokens, f"p{n}@example.com")).status_code == 201
    problem(await link(cloud, tokens, "one.more@example.com"), 409)
    assert len((await cloud.account(tokens))["identities"]) == MAX_IDENTITIES


async def test_removing_an_identity(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    first, second = (await cloud.account(tokens))["identities"]
    response = await remove(
        cloud, tokens, first["id"], await cloud.id_token("linh.work@example.com")
    )
    assert response.status_code == 204, response.text
    account = await cloud.account(tokens)
    assert account["identities"] == [second]
    assert account["etag"] == 'W/"3"'
    # The identity removed signs in no more to the account.
    other = await cloud.sign_in("linh@example.com")
    assert (await cloud.account(other))["id"] != account["id"]


async def test_removing_needs_a_fresh_sign_in_with_one_that_stays(
    cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    await cloud.sign_in("an@example.com")
    first, _ = (await cloud.account(tokens))["identities"]
    for id_token in (
        await cloud.id_token("linh@example.com"),  # the one removed
        await issued_long_ago(cloud, monkeypatch, "linh.work@example.com"),
        await cloud.id_token("an@example.com"),
        "not.a.token",
    ):
        problem(await remove(cloud, tokens, first["id"], id_token), 403, "recent_sign_in_required")
    assert (await cloud.account(tokens))["etag"] == 'W/"2"'


async def test_the_last_identity_is_refused_before_the_id_token_is_read(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    [only] = (await cloud.account(tokens))["identities"]
    unread = await cloud.id_token("linh@example.com")
    for id_token in ("not.a.token", unread):
        problem(await remove(cloud, tokens, only["id"], id_token), 409, "last_identity")
    # Its nonce is still unused.
    response = await link(cloud, tokens, "linh.work@example.com", account_id_token=unread)
    assert response.status_code == 201, response.text


async def test_two_removals_at_once_leave_one_identity(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    account = await cloud.account(tokens)
    first, second = account["identities"]
    async with holding(cloud, account["id"]) as holder:
        removing = asyncio.create_task(
            remove(cloud, tokens, first["id"], await cloud.id_token("linh.work@example.com"))
        )
        await waits_for_the_account(holder)
        # The other removal, which takes the account first, and removes the identity that
        # this one would keep.
        await delete_identity(holder, second["id"])
    problem(await removing, 409, "last_identity")
    assert (await cloud.account(tokens))["identities"] == [first]


async def test_an_identity_that_goes_while_a_link_waits_proves_nothing(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    account = await cloud.account(tokens)
    first, second = account["identities"]
    async with holding(cloud, account["id"]) as holder:
        proof = await cloud.id_token("linh.work@example.com")
        linking = asyncio.create_task(link(cloud, tokens, "linh.old@example.com", proof))
        await waits_for_the_account(holder)
        # Removed meanwhile, by a removal that takes the account first.
        await delete_identity(holder, second["id"])
    problem(await linking, 403, "recent_sign_in_required")
    assert (await cloud.account(tokens))["identities"] == [first]


async def test_a_sign_in_whose_identity_goes_while_it_waits_makes_an_account(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    account = await cloud.account(tokens)
    first, second = account["identities"]
    async with holding(cloud, account["id"]) as holder:
        signing_in = asyncio.create_task(cloud.sign_in("linh.work@example.com"))
        await waits_for_the_account(holder)
        # Removed meanwhile, by a removal that takes the account first.
        await delete_identity(holder, second["id"])
    # An identity linked to none creates an account (the app API, Signing in).
    theirs = await cloud.account(await signing_in)
    assert theirs["id"] != account["id"]
    [identity] = theirs["identities"]
    assert identity["email"] == "linh.work@example.com"
    assert identity["id"] != second["id"]
    assert (await cloud.account(tokens))["identities"] == [first]


async def test_a_sign_in_whose_identity_moves_while_it_waits_follows_it(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    account = await cloud.account(tokens)
    second = account["identities"][1]
    theirs = await cloud.account(await cloud.sign_in("an@example.com"))
    async with holding(cloud, account["id"]) as holder:
        signing_in = asyncio.create_task(cloud.sign_in("linh.work@example.com"))
        await waits_for_the_account(holder)
        # Removed, then linked to another account, meanwhile.
        await holder.execute(
            text("UPDATE accounts.identities SET account_id = :account WHERE id = :id"),
            {"account": uuid.UUID(theirs["id"]), "id": uuid.UUID(second["id"])},
        )
    assert (await cloud.account(await signing_in))["id"] == theirs["id"]


@asynccontextmanager
async def holding(cloud: Cloud, account_id: str) -> AsyncIterator[AsyncConnection]:
    """A transaction of its own that holds the account, as a change to it does, until the
    block ends."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        async with engine.begin() as holder:
            await holder.execute(
                text("SELECT 1 FROM accounts.accounts WHERE id = :id FOR UPDATE"),
                {"id": uuid.UUID(account_id)},
            )
            yield holder
    finally:
        await engine.dispose()


async def waits_for_the_account(holder: AsyncConnection) -> None:
    """Until a request waits for the account that ``holder`` holds."""
    async with asyncio.timeout(20):
        while True:
            async with holder.engine.connect() as watcher:
                found = await watcher.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND query LIKE '%FOR UPDATE%' AND query LIKE '%accounts.accounts%'"
                    )
                )
            if found.scalar_one() >= 1:
                return
            await asyncio.sleep(0.05)


async def delete_identity(holder: AsyncConnection, identity_id: str) -> None:
    await holder.execute(
        text("DELETE FROM accounts.identities WHERE id = :id"), {"id": uuid.UUID(identity_id)}
    )


async def test_an_identity_to_remove_is_one_of_the_account_s(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    theirs = await cloud.sign_in("an@example.com")
    [their_identity] = (await cloud.account(theirs))["identities"]
    for target in (their_identity["id"], str(uuid.uuid7()), "not-an-id"):
        id_token = await cloud.id_token("linh.work@example.com")
        problem(await remove(cloud, tokens, target, id_token), 404)
    assert len((await cloud.account(theirs))["identities"]) == 1


async def test_an_identity_is_removed_with_post_only(cloud) -> None:
    """1.15's DELETE, which the cloud serves no more."""
    tokens = await cloud.sign_in("linh@example.com")
    await link(cloud, tokens, "linh.work@example.com")
    first, _ = (await cloud.account(tokens))["identities"]
    response = await cloud.http.delete(
        f"/app/v1/account/identities/{first['id']}", headers=bearer(tokens)
    )
    problem(response, 404)
    assert len((await cloud.account(tokens))["identities"]) == 2


async def test_deleting_the_account(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    elsewhere = await cloud.sign_in("linh@example.com", label="iPhone 16")
    await cloud.sign_in("an@example.com")
    response = await cloud.http.post(
        "/app/v1/account:delete",
        json={"id_token": await cloud.id_token("linh@example.com")},
        headers=bearer(tokens),
    )
    assert response.status_code == 204, response.text
    # Every session has ended, at once.
    for each in (tokens, elsewhere):
        problem(await cloud.http.get("/app/v1/account", headers=bearer(each)), 401)
    [[accounts]] = await cloud.sql("SELECT count(*) FROM accounts.accounts")
    [[sessions]] = await cloud.sql("SELECT count(*) FROM accounts.sessions")
    [[identities]] = await cloud.sql("SELECT count(*) FROM accounts.identities")
    assert (accounts, sessions, identities) == (1, 1, 1)  # the other person's
    # Signing in again makes a new account.
    again = await cloud.sign_in("linh@example.com")
    assert (await cloud.account(again))["etag"] == 'W/"1"'


async def test_deleting_needs_a_fresh_sign_in_with_one_of_its_identities(
    cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    for id_token in (
        await issued_long_ago(cloud, monkeypatch, "linh@example.com"),
        await cloud.id_token("an@example.com"),
        "not.a.token",
    ):
        response = await cloud.http.post(
            "/app/v1/account:delete", json={"id_token": id_token}, headers=bearer(tokens)
        )
        problem(response, 403, "recent_sign_in_required")
    assert (await cloud.account(tokens))["etag"] == 'W/"1"'


async def test_unknown_paths_and_methods_answer_problems(cloud) -> None:
    problem(await cloud.http.get("/app/v1/nothing"), 404)
    problem(await cloud.http.put("/app/v1/account"), 405)


async def test_a_name_is_kept_trimmed(cloud) -> None:
    tokens = await cloud.sign_in()
    response = await cloud.http.patch(
        "/app/v1/account", json={"display_name": spaced("Linh Nguyễn")}, headers=bearer(tokens)
    )
    assert conforms(response, "account")["display_name"] == "Linh Nguyễn"
    assert (await cloud.account(tokens))["display_name"] == "Linh Nguyễn"

# SPDX-License-Identifier: MIT
"""Signing in: the nonce and the exchange (the app API, Signing in)."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote_plus, urlencode

import jwt
import pytest
from app_api import (
    ADDRESS,
    CLIENT,
    EXCHANGE,
    ID_TOKEN,
    bearer,
    oauth_error,
    problem,
    spaced,
)
from outage import LOOPBACK, Outage, unused_port
from redis import exceptions

from ai_cloud.accounts.adapters import development
from ai_cloud.shared import rates
from ai_cloud.shared.protocols import platform_dir

pytestmark = pytest.mark.anyio


async def test_a_first_sign_in_makes_the_account(cloud) -> None:
    tokens = await cloud.sign_in("Linh@Example.com")
    assert tokens["token_type"] == "Bearer"
    assert tokens["issued_token_type"] == "urn:ietf:params:oauth:token-type:access_token"
    assert tokens["expires_in"] == cloud.settings.accounts.access_lifetime
    account = await cloud.account(tokens)
    assert account["display_name"] == "Linh"
    assert account["email"] == "Linh@Example.com"
    assert account["languages"] == []
    assert account["etag"] == 'W/"1"'
    [identity] = account["identities"]
    assert identity["provider"] == "development"
    assert identity["email"] == "Linh@Example.com"


async def test_the_same_identity_signs_in_to_the_same_account(cloud) -> None:
    first = await cloud.account(await cloud.sign_in("linh@example.com"))
    second = await cloud.account(await cloud.sign_in("LINH@example.com", label="iPhone 16"))
    assert second["id"] == first["id"]
    [before], [after] = first["identities"], second["identities"]
    assert after["id"] == before["id"]
    # The identity's email follows what its provider says now; the account's stays.
    assert after["email"] == "LINH@example.com"
    assert second["email"] == "linh@example.com"
    other = await cloud.account(await cloud.sign_in("an@example.com"))
    assert other["id"] != first["id"]


async def test_a_nonce_is_good_for_one_sign_in(cloud) -> None:
    nonce = await cloud.nonce()
    assert (await cloud.exchange(await cloud.id_token(nonce=nonce))).status_code == 200
    again = await cloud.exchange(await cloud.id_token(nonce=nonce))
    assert "nonce" in oauth_error(again, "invalid_grant")


async def test_while_redis_cannot_be_reached_a_sign_in_waits(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the nonces' store: 503 temporarily_unavailable with no Retry-After, as the token
    endpoint answers a provider that cannot be reached, and the nonce stays unused
    (docs/decisions/0027-rates-without-redis.md)."""
    outage = Outage(monkeypatch)
    cloud = await make_cloud()
    id_token = await cloud.id_token()
    await outage.cut()
    try:
        refused = await cloud.exchange(id_token)
    finally:
        await outage.mend()
    oauth_error(refused, "temporarily_unavailable", 503)
    assert "retry-after" not in refused.headers
    assert (await cloud.exchange(id_token)).status_code == 200


@pytest.mark.parametrize(
    ("read_only", "stale"), [("yes", "yes"), ("no", "no")], ids=["read-only", "master down"]
)
async def test_while_redis_is_a_replica_cut_off_from_its_primary_a_sign_in_waits(
    cloud, read_only: str, stale: str
) -> None:
    """A replica refuses each write with READONLY while replica-read-only is on, as by
    default; once it serves no stale data, it refuses nearly every command that READONLY lets
    through with MASTERDOWN, which Redis checks after READONLY, as after a failover that left
    the cloud on one (Redis 8.12.2, server.c, processCommand). A rate's script, which declares
    no flags, meets the same: MASTERDOWN before it runs, and READONLY at its first write, whose
    code its error keeps (script.c, scriptPrepareForRun and scriptVerifyWriteCommandAllow;
    script_lua.c, luaCallFunction). As while Redis cannot be reached: 503, as OAuth's
    temporarily_unavailable at the token endpoint, with no Retry-After, and the nonce stays
    unused (docs/decisions/0029-a-database-that-cannot-serve.md)."""
    id_token = await cloud.id_token()
    chosen = {"replica-read-only": read_only, "replica-serve-stale-data": stale}
    served = {}
    for option, value in chosen.items():
        served[option] = (await cloud.redis("CONFIG GET", option))[option]
        await cloud.redis("CONFIG SET", option, value)
    # Nothing listens there, in Redis's container either.
    await cloud.redis("REPLICAOF", LOOPBACK, unused_port())
    try:
        refused = await cloud.exchange(id_token)
        not_rated = await cloud.http.post("/app/v1/nonces")
    finally:
        await cloud.redis("REPLICAOF", "NO", "ONE")
        for option, value in served.items():
            await cloud.redis("CONFIG SET", option, value)
    oauth_error(refused, "temporarily_unavailable", 503)
    assert "retry-after" not in refused.headers
    problem(not_rated, 503)
    assert "retry-after" not in not_rated.headers
    assert (await cloud.exchange(id_token)).status_code == 200


async def test_while_redis_s_memory_is_full_a_nonce_waits(
    cloud, caplog: pytest.LogCaptureFixture
) -> None:
    """Redis at its maxmemory, under noeviction, refuses a write with OOM, which waiting
    mends as keys expire, as PostgreSQL's class 53 does: the nonce's rate cannot count, 503
    with no Retry-After, of which the rates warn once (Redis 8.12.2, script.c,
    scriptVerifyOOM; docs/decisions/0030-an-outage-told-from-a-store-set-up-wrong.md)."""
    caplog.set_level(logging.INFO, logger=rates.__name__)
    # The policy first, and back last: a policy that evicts, under a maxmemory of 1 byte,
    # would evict every key.
    chosen = {"maxmemory-policy": "noeviction", "maxmemory": "1"}
    served = {}
    for option, value in chosen.items():
        served[option] = (await cloud.redis("CONFIG GET", option))[option]
        await cloud.redis("CONFIG SET", option, value)
    try:
        refused = await cloud.http.post("/app/v1/nonces")
    finally:
        for option, value in reversed(served.items()):
            await cloud.redis("CONFIG SET", option, value)
    problem(refused, 503)
    assert "retry-after" not in refused.headers
    warned = [record for record in caplog.records if record.name == rates.__name__]
    assert [getattr(record, "cause", None) for record in warned] == ["OutOfMemoryError"]
    assert await cloud.nonce()


async def test_while_redis_refuses_the_cloud_s_credentials_a_request_fails_as_the_cloud_s_own(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not an outage, which waiting does not mend, and which would answer 503 for as long as
    it lasts: the error itself, at the nonce's rate and at the nonces' store alike, which the
    server answers 500 and logs (docs/decisions/0030-an-outage-told-from-a-store-set-up-
    wrong.md)."""
    outage = Outage(monkeypatch)
    cloud = await make_cloud()
    id_token = await cloud.id_token()
    await outage.misconfigure()
    with pytest.raises(exceptions.AuthenticationError):
        await cloud.http.post("/app/v1/nonces")
    with pytest.raises(exceptions.AuthenticationError):
        await cloud.exchange(id_token)


async def test_a_nonce_the_cloud_did_not_issue_is_refused(cloud) -> None:
    response = await cloud.exchange(await cloud.id_token(nonce="A" * 43))
    assert "nonce" in oauth_error(response, "invalid_grant")


async def test_a_nonce_expires_with_its_lifetime(cloud) -> None:
    nonce = await cloud.nonce()
    remaining = await cloud.redis("PTTL", f"accounts:nonce:{nonce}")
    assert 0 < remaining <= cloud.settings.accounts.nonce_lifetime * 1000


async def test_an_address_gets_so_many_nonces(make_cloud) -> None:
    cloud = await make_cloud(accounts={"nonce_rate": {"limit": 3, "period": 60}})
    for _ in range(3):
        await cloud.nonce()
    refused = await cloud.http.post("/app/v1/nonces")
    problem(refused, 429)
    assert int(refused.headers["retry-after"]) == 20  # the next is due in 60 / 3 seconds
    [key] = await cloud.redis("KEYS", "accounts:nonce-rate:*")
    assert key.decode() == f"accounts:nonce-rate:{ADDRESS}"


async def test_a_token_from_an_unknown_issuer_is_refused(cloud) -> None:
    nonce = await cloud.nonce()
    claims = {"iss": "https://elsewhere.example", "aud": CLIENT, "sub": "x", "nonce": nonce}
    now = int(time.time())
    forged = jwt.encode({**claims, "iat": now, "exp": now + 60}, "secret" * 8, "HS256")
    assert "issuer" in oauth_error(await cloud.exchange(forged), "invalid_grant")
    # The nonce was not used up by a token that failed.
    assert (await cloud.exchange(await cloud.id_token(nonce=nonce))).status_code == 200


async def test_a_forged_token_of_a_known_issuer_is_refused(cloud) -> None:
    token = await cloud.id_token()
    claims = jwt.decode(token, options={"verify_signature": False})
    kid = jwt.get_unverified_header(token)["kid"]
    # Signed with no key, with a secret, or with an unknown key: never what the
    # provider's key would sign.
    for algorithm, key, header in (
        ("none", None, {"kid": kid}),
        ("HS256", "secret" * 8, {"kid": kid}),
        ("HS256", "secret" * 8, {"kid": "made-up"}),
    ):
        forged = jwt.encode(claims, key, algorithm, headers=header)
        oauth_error(await cloud.exchange(forged), "invalid_grant")
    # A genuine token whose signature was changed.
    head, body, signature = token.split(".")
    other = "AAAA" if signature[:4] != "AAAA" else "BBBB"
    tampered = f"{head}.{body}.{other}{signature[4:]}"
    assert "signature" in oauth_error(await cloud.exchange(tampered), "invalid_grant")
    # None of them used the nonce up.
    assert (await cloud.exchange(token)).status_code == 200


@pytest.mark.parametrize(
    "token", ["not-a-token", "a.b.c", "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOjF9.c2ln"]
)
async def test_a_malformed_token_is_refused(cloud, token: str) -> None:
    oauth_error(await cloud.exchange(token), "invalid_grant")


async def test_an_expired_token_is_refused(cloud, monkeypatch: pytest.MonkeyPatch) -> None:
    lifetime = cloud.settings.accounts.development.id_token_lifetime
    then = time.time() - lifetime - cloud.settings.tokens.leeway - 5
    monkeypatch.setattr(development, "time", SimpleNamespace(time=lambda: then))
    expired = await cloud.id_token()
    monkeypatch.undo()
    assert "expired" in oauth_error(await cloud.exchange(expired), "invalid_grant")


async def test_an_unknown_client_is_refused(cloud) -> None:
    response = await cloud.exchange(await cloud.id_token(), client_id="someone-else")
    oauth_error(response, "invalid_client", 401)


@pytest.mark.parametrize(
    ("form", "error", "says"),
    [
        ({"client_id": CLIENT}, "invalid_request", "grant_type"),
        ({"grant_type": "password", "client_id": CLIENT}, "unsupported_grant_type", "grant"),
        (
            {"grant_type": EXCHANGE, "subject_token": "x", "client_id": CLIENT},
            "invalid_request",
            "subject_token_type",
        ),
        (
            {
                "grant_type": EXCHANGE,
                "subject_token": "x",
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "client_id": CLIENT,
            },
            "invalid_request",
            "subject_token_type",
        ),
        (
            {
                "grant_type": EXCHANGE,
                "subject_token": "x" * 8193,
                "subject_token_type": ID_TOKEN,
                "client_id": CLIENT,
            },
            "invalid_request",
            "maxLength",
        ),
    ],
)
async def test_a_malformed_request_says_what_is_wrong(cloud, form, error, says) -> None:
    description = oauth_error(await cloud.http.post("/app/token", data=form), error)
    assert says in description
    # What was sent is not repeated back: it might be a token.
    assert "x" * 50 not in description


# ai-platform's vectors of the OAuth forms, each sent to its endpoint as the app sends it: a
# form, in which a token, the app's identifier and Apple's code take at most three bytes for
# each character, for they are written in base64url and dots and in printable ASCII (the app
# API, since 1.8).
FORMS = {
    "token_exchange_request": "/app/token",
    "refresh_request": "/app/token",
    "revoke_request": "/app/revoke",
}
VECTORS = json.loads(
    (platform_dir().parent / "vectors" / "validating.json").read_text(encoding="utf-8")
)["vectors"]


@pytest.mark.parametrize(
    "vector",
    [
        pytest.param(vector, id=vector["id"])
        for vector in VECTORS
        if vector["protocol"] == "app" and vector["definition"] in FORMS
    ],
)
async def test_a_form_is_checked_as_every_side_checks_it(cloud, vector) -> None:
    form = json.loads(vector["text"])
    body = "&".join(f"{_form_component(name)}={_form_component(form[name])}" for name in form)
    response = await cloud.http.post(
        FORMS[vector["definition"]],
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if vector["result"] == "valid":
        # The form passes to the service, which refuses what is no token or client of the
        # cloud's, but revokes whatever the token was (RFC 7009, 2.2).
        if FORMS[vector["definition"]] == "/app/revoke" and form["client_id"] == CLIENT:
            assert response.status_code == 200, response.text
        else:
            assert response.status_code in {400, 401}, response.text
            assert response.json()["error"] in {"invalid_client", "invalid_grant"}
        return
    where, _, rule = oauth_error(response, "invalid_request").partition(": ")
    assert vector["keyword"] in rule
    # The field is named, never what it holds: it might be a token.
    assert form[where] not in rule


def _form_component(text: str) -> str:
    """``text`` in a form as the app writes it, as the WHATWG URL Standard serializes one:
    every byte but letters, digits and ``*-._`` percent-encoded, and a space as ``+``
    (ai-app's ``formEncode``). Python's ``urlencode`` leaves a ``~`` as it is."""
    return quote_plus(text, safe="*").replace("~", "%7E")


async def test_a_field_may_not_come_twice(cloud) -> None:
    body = f"grant_type={EXCHANGE}&subject_token=a&subject_token=b&client_id={CLIENT}"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    response = await cloud.http.post("/app/token", content=body, headers=headers)
    assert "repeated" in oauth_error(response, "invalid_request")


async def test_an_empty_field_counts_as_absent(cloud) -> None:
    response = await cloud.exchange(await cloud.id_token(), label="")
    assert response.status_code == 200
    sessions = await cloud.http.get(
        "/app/v1/account/sessions",
        headers={"Authorization": f"Bearer {response.json()['access_token']}"},
    )
    assert "label" not in sessions.json()["sessions"][0]


async def test_the_token_endpoint_takes_a_form(cloud) -> None:
    response = await cloud.http.post("/app/token", json={"grant_type": EXCHANGE})
    assert "application/x-www-form-urlencoded" in oauth_error(response, "invalid_request")


@pytest.mark.parametrize(
    "label",
    ["Pixel\u00008", "\u200b ", "\ufe0fPixel", "Pixel\U000e0041", "P" * 101],
    ids=["control", "blank", "selector-first", "tag", "long"],
)
async def test_a_session_label_that_breaks_the_rules_of_names_is_refused(cloud, label) -> None:
    """Each of the app API's four rules of names, and its length."""
    response = await cloud.exchange(await cloud.id_token(), label=label)
    assert "session_label" in oauth_error(response, "invalid_request")


@pytest.mark.parametrize(
    ("name", "email", "display_name"),
    [
        ("\u202eLinh\u2069\r\n", "linh@example.com", "Linh"),
        ("\u3000\ufe0fLinh Nguy\u1ec5n\u00a0", None, "Linh Nguy\u1ec5n"),
        ("\u200b", "minh\u202e.anh@example.com", "minh.anh"),
        ("\ufe0f\U000e0041", None, "Person"),
        ("\u3164", "\u200b@example.com", "Person"),
    ],
    ids=["cleaned", "trimmed", "email", "neither", "email-shows-nothing"],
)
async def test_an_account_starts_with_the_provider_s_name_cleaned(
    cloud, name: str, email: str | None, display_name: str
) -> None:
    """Or else the email's before the @, or else the cloud's word for a person, in English, as a
    new account has no languages: a sign-in never fails for want of a name (the app API 1.15,
    Names)."""
    response = await cloud.exchange(await cloud.id_token(email, name))
    assert response.status_code == 200, response.text
    account = await cloud.account(response.json())
    assert account["display_name"] == display_name
    assert account["etag"] == 'W/"1"'


async def _id_token_of_claims(
    cloud, monkeypatch: pytest.MonkeyPatch, claims: Callable[[dict[str, Any]], str]
) -> str:
    """An ID token of the development provider, signed over the JSON that ``claims`` writes of
    the claims that it would hold."""

    def encode(self: Any, payload: dict[str, Any], *_: Any, **__: Any) -> bytes:
        return claims(payload).encode()

    with monkeypatch.context() as patched:
        patched.setattr(jwt.api_jwt.PyJWT, "_encode_payload", encode)
        return await cloud.id_token("linh@example.com", "Linh")


MARK = "Marker"  # in a claim that the cloud refuses, which no log may hold


@pytest.mark.parametrize(
    "claims",
    [
        lambda claims: json.dumps({**claims, "name": MARK + "\ud800"}),
        lambda claims: json.dumps({**claims, "email": MARK + "\udfff@example.com"}),
        lambda claims: json.dumps({**claims, "sub": MARK + "\udc00"}),
        lambda claims: json.dumps({**claims, "nonce": MARK + "\u0000"}),
        lambda claims: json.dumps(claims)[:-1] + f',"name":"{MARK}"}}',
        lambda claims: json.dumps(claims)[:-1] + f',"extra":{"[" * 64}{"]" * 64}}}',
        lambda claims: f'["{MARK}"]',
    ],
    ids=["name", "email", "sub", "nul", "repeated", "deep", "array"],
)
async def test_claims_that_no_side_holds_are_refused(
    cloud, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, claims
) -> None:
    """A provider's claims are read as every body is (ai-platform's ADR-0014): a lone surrogate
    would fail the account's INSERT, with its value in the error (ai-cloud#57, F2)."""
    token = await _id_token_of_claims(cloud, monkeypatch, claims)
    assert "malformed" in oauth_error(await cloud.exchange(token), "invalid_grant")
    [[accounts]] = await cloud.sql("SELECT count(*) FROM accounts.accounts")
    assert accounts == 0
    assert "a token request was refused" in [record.getMessage() for record in caplog.records]
    for record in caplog.records:
        assert MARK not in record.getMessage()
        assert not any(MARK in str(value) for value in record.__dict__.values())


async def test_claims_written_as_the_provider_writes_them_are_taken(
    cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 64 deep at most, as every side reads, and the escape of a pair, which is one character.
    def claims(claims: dict[str, Any]) -> str:
        text = json.dumps({**claims, "name": "Linh \U0001f600"})
        return text[:-1] + f',"extra":{"[" * 63}{"]" * 63}}}'

    token = await _id_token_of_claims(cloud, monkeypatch, claims)
    response = await cloud.exchange(token)
    assert response.status_code == 200, response.text
    assert (await cloud.account(response.json()))["display_name"] == "Linh \U0001f600"


async def test_the_development_provider_is_absent_elsewhere(make_cloud) -> None:
    cloud = await make_cloud(accounts={"development": {"enabled": False}})
    response = await cloud.http.post(
        "/app/v1/development/id-tokens", json={"nonce": "A" * 43, "display_name": "Test"}
    )
    problem(response, 404)


async def test_the_development_provider_checks_its_requests(cloud) -> None:
    url = "/app/v1/development/id-tokens"
    problem(await cloud.http.post(url, json={"nonce": "short", "display_name": "T"}), 400)
    body = {"nonce": "A" * 43, "display_name": "T", "email": "t\u0000@example.com"}
    problem(await cloud.http.post(url, json=body), 400)


async def test_two_first_sign_ins_of_one_identity_make_one_account(cloud) -> None:
    id_tokens = [await cloud.id_token("new@example.com") for _ in range(4)]
    answers = await asyncio.gather(*(cloud.exchange(id_token) for id_token in id_tokens))
    assert [answer.status_code for answer in answers] == [200] * 4
    accounts = {(await cloud.account(answer.json()))["id"] for answer in answers}
    assert len(accounts) == 1
    [[identities]] = await cloud.sql("SELECT count(*) FROM accounts.identities")
    assert identities == 1


async def test_a_sign_in_after_the_account_is_deleted_makes_a_new_one(cloud) -> None:
    tokens = await cloud.sign_in("linh@example.com")
    before = (await cloud.account(tokens))["id"]
    deleted = await cloud.http.post(
        "/app/v1/account:delete",
        json={"id_token": await cloud.id_token("linh@example.com")},
        headers=bearer(tokens),
    )
    assert deleted.status_code == 204
    again = await cloud.sign_in("linh@example.com")
    assert (await cloud.account(again))["id"] != before


# The cloud's address: "A request's body holds up to 64 KiB, 65,536 bytes as sent".
LARGEST_BODY = 65_536


@pytest.mark.parametrize("declared", [True, False], ids=["with its length", "without"])
@pytest.mark.parametrize("size", [LARGEST_BODY, LARGEST_BODY + 1])
async def test_a_body_is_so_large_at_most(cloud, size: int, declared: bool) -> None:
    """A body of 64 KiB is read, and a larger one gets 413: at once when it says how long it
    is, and otherwise as it comes, at every endpoint, OAuth's included (the app API, The
    cloud's address)."""
    tokens = await cloud.sign_in()
    start, end = b'{"languages": ["vi"], "padding": "', b'"}'
    change = start + b"x" * (size - len(start) - len(end)) + end
    form = urlencode({"grant_type": EXCHANGE, "client_id": CLIENT, "subject_token": ""})
    token = (form + "x" * (size - len(form))).encode()
    assert len(change) == len(token) == size

    async def chunks(body: bytes) -> AsyncIterator[bytes]:
        for at in range(0, len(body), 4096):
            yield body[at : at + 4096]

    changed = await cloud.http.patch(
        "/app/v1/account",
        content=change if declared else chunks(change),
        headers={**bearer(tokens), "Content-Type": "application/json"},
    )
    exchanged = await cloud.http.post(
        "/app/token",
        content=token if declared else chunks(token),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    if size > LARGEST_BODY:
        problem(changed, 413)
        problem(exchanged, 413)
        return
    # Read whole: a field that the cloud does not know is no matter, and an ID token so long
    # is no valid one.
    assert changed.status_code == 200, changed.text
    assert changed.json()["languages"] == ["vi"]
    assert exchanged.status_code == 400, exchanged.text


async def test_a_session_label_is_kept_trimmed(cloud) -> None:
    response = await cloud.exchange(await cloud.id_token(), label=spaced("Pixel 8"))
    assert response.status_code == 200, response.text
    sessions = await cloud.http.get(
        "/app/v1/account/sessions",
        headers={"Authorization": f"Bearer {response.json()['access_token']}"},
    )
    assert [session["label"] for session in sessions.json()["sessions"]] == ["Pixel 8"]

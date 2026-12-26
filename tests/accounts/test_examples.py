# SPDX-License-Identifier: MIT
"""The app API's examples of signing in and of the account (platform/protocols/app/examples),
from beginning to end, against a whole cloud. The development provider stands in for Google
and Apple, whose ID tokens the tests cannot make. And the test that replays each example of
the app API."""

import base64
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx2
import pytest
from app_api import Cloud, bearer, problem
from examples import unaccounted
from outage import DatabaseOutage, ended

from ai_cloud.accounts.adapters import development
from ai_cloud.shared.protocols import platform_dir

pytestmark = pytest.mark.anyio

# What the cloud makes up anew each time, for what the example made up, and what it times.
LEARNED = ("id", "access_token", "refresh_token", "nonce", "id_token")
TIMED = ("create_time", "last_use_time")
# Words for logs, which the protocol leaves to each side.
FOR_LOGS = ("detail", "error_description")
# OAuth's endpoints, which take forms (RFC 6749, 4.1.3; RFC 7009, 2.1).
FORMS = ("/app/token", "/app/revoke")
ID_TOKENS = ("id_token", "account_id_token", "subject_token")
# The app's own refresh token, in a form.
REFRESH_TOKENS = ("refresh_token", "token")

# The app API's examples, and the test that replays each.
REPLAYED = {
    "account.json": "accounts/test_examples.py::test_the_account_example_runs_as_it_says",
    "development.json": "accounts/test_examples.py::test_the_development_example_runs_as_it_says",
    "sign-in.json": "accounts/test_examples.py::test_the_sign_in_example_runs_as_it_says",
    "homes.json": "accounts/test_homes.py::test_the_example_runs_as_it_says",
    "names.json": "accounts/test_homes.py::test_the_names_example_runs_as_it_says",
    "devices.json": "devices/test_example.py::test_the_example_runs_as_it_says",
    "updates.json": "devices/test_example.py::test_the_updates_example_runs_as_it_says",
    "update-requests.json": (
        "devices/test_example.py::test_the_update_requests_example_runs_as_it_says"
    ),
    "drop-in.json": "drop_ins/test_drop_ins.py::test_the_drop_in_examples_run_as_they_say",
    "setup-open.json": "devices/test_example.py::test_the_setup_open_example_runs_as_it_says",
    "relay-rates.json": "devices/test_example.py::test_the_relay_rates_example_runs_as_it_says",
    "drop-in-records.json": (
        "drop_ins/test_drop_ins.py::test_the_example_of_deleting_the_ended_records_runs_as_it_says"
    ),
    "held.json": "devices/test_example.py::test_the_held_example_runs_as_it_says",
    "sign-out.json": "accounts/test_examples.py::test_the_sign_out_example_runs_as_it_says",
}
# The examples that no test replays, and why: those of minor versions above the one that the
# cloud serves (README). The cloud serves every one now.
LEFT_OUT: dict[str, str] = {}


def example(name: str) -> list[dict[str, Any]]:
    path = platform_dir() / "app" / "examples" / name
    return json.loads(path.read_text(encoding="utf-8"))["messages"]


def claims(id_token: str) -> dict[str, Any]:
    """What an example's ID token says, unverified: it is the example's."""
    payload = id_token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


class Replay:
    """The app of an example, against ``cloud``, holding ``tokens``: those that the cloud
    gave it last."""

    def __init__(self, cloud: Cloud, tokens: dict[str, Any] | None = None) -> None:
        self.cloud = cloud
        self.tokens = tokens or {}
        self.known: dict[str, str] = {}
        # The email of each person of the example, by their subject: Apple names it in its
        # first ID token alone, and the stand-in's subject is its email.
        self.emails: dict[str, str | None] = {}

    def ours(self, value: Any) -> Any:
        """``value`` with what the cloud made up in place of what the example did."""
        if isinstance(value, str):
            for theirs, mine in self.known.items():
                value = value.replace(theirs, mine)
        elif isinstance(value, dict):
            value = {key: self.ours(each) for key, each in value.items()}
        elif isinstance(value, list):
            value = [self.ours(each) for each in value]
        return value

    async def stand_in(self, theirs: str) -> str:
        """The cloud's ID token in place of the example's ``theirs``: the one that the cloud
        gave, or the development provider's, for the same person and the cloud's nonce."""
        if theirs in self.known:
            return self.known[theirs]
        said = claims(theirs)
        email = self.emails.setdefault(said["sub"], said.get("email"))
        # Apple's names no one: the examples' person is Linh.
        name = said.get("name", "Linh")
        return await self.cloud.id_token(email, name, nonce=self.known[said["nonce"]])

    async def send(self, method: str, target: str, body: dict[str, Any] | None) -> httpx2.Response:
        if body is not None:
            tokens = {key: await self.stand_in(body[key]) for key in ID_TOKENS if key in body}
            body = self.ours(body) | tokens
        if target in FORMS:
            assert body is not None
            for key in REFRESH_TOKENS:
                # One that the example did not show the cloud giving: the app held it first.
                if key in body and body[key] not in self.known.values():
                    body[key] = self.tokens["refresh_token"]
            return await self.cloud.http.post(target, data=body)
        headers = bearer(self.tokens) if self.tokens else {}
        return await self.cloud.http.request(method, target, json=body, headers=headers)

    def learn(self, expected: Any, answered: Any) -> None:
        """Note what the cloud made up, and compare the rest."""
        if isinstance(expected, dict):
            assert isinstance(answered, dict), answered
            assert set(answered) - set(FOR_LOGS) == set(expected) - set(FOR_LOGS), answered
            for key, value in expected.items():
                if key in FOR_LOGS or key in TIMED:
                    continue
                if key in LEARNED:
                    assert isinstance(answered[key], str), answered
                    assert self.known.setdefault(value, answered[key]) == answered[key], key
                elif key == "provider":
                    assert answered[key] == development.NAME  # the stand-in
                else:
                    self.learn(value, answered[key])
            if "access_token" in answered:
                self.tokens = answered
        elif isinstance(expected, list):
            assert isinstance(answered, list), answered
            for each, other in zip(expected, answered, strict=True):
                self.learn(each, other)
        else:
            assert self.ours(expected) == answered

    async def run(
        self, name: str, notes: Mapping[str, Callable[[], Awaitable[None]]] | None = None
    ) -> None:
        """Send each request of the example ``name``, and check each answer; at each note that
        begins as one of ``notes`` says, what it does."""
        notes = dict(notes or {})
        messages = iter(example(name))
        for message in messages:
            if "note" in message:
                for start in [start for start in notes if message["note"].startswith(start)]:
                    await notes.pop(start)()
                continue
            method, target = message["request"].split(" ", 1)
            answer = next(messages)
            response = await self.send(method, self.ours(target), message.get("message"))
            assert response.status_code == answer["status"], (target, response.text)
            if "message" in answer:
                self.learn(answer["message"], response.json())
        assert not notes, f"no such note: {list(notes)}"


def test_every_app_example_is_replayed() -> None:
    assert unaccounted("app", REPLAYED, LEFT_OUT) == []


def test_what_an_inventory_misses_is_named() -> None:
    replayed = dict(REPLAYED)
    del replayed["homes.json"]
    replayed["gone.json"] = REPLAYED["account.json"]
    replayed["names.json"] = "accounts/test_homes.py::test_the_example"
    replayed["sign-in.json"] = "accounts/test_gone.py::test_the_sign_in_example_runs_as_it_says"
    left_out = LEFT_OUT | {"account.json": "Why.", "left.json": "Why."}
    assert unaccounted("app", replayed, left_out) == [
        "homes.json: neither replayed nor left out",
        "gone.json: no example",
        "left.json: no example",
        "account.json: replayed and left out",
        "names.json: no test accounts/test_homes.py::test_the_example",
        "sign-in.json: no test accounts/test_gone.py::test_the_sign_in_example_runs_as_it_says",
    ]


async def test_the_development_example_runs_as_it_says(cloud: Cloud) -> None:
    await Replay(cloud).run("development.json")


async def test_the_sign_in_example_runs_as_it_says(cloud: Cloud) -> None:
    await Replay(cloud).run("sign-in.json")


async def test_the_account_example_runs_as_it_says(make_cloud: Callable[..., Any]) -> None:
    # The family's four sign-ins, the iPhone's and the example's six nonces come from one
    # address, past the ten a minute that it gets.
    cloud: Cloud = await make_cloud(accounts={"nonce_rate": {"limit": 11, "period": 60}})
    # As the example begins: the owner of a home with members, signed in on two phones, as
    # sign-in.json has it, the iPhone last.
    family = await cloud.family()
    iphone = await cloud.sign_in("linh@example.com", "Linh", label="iPhone 16")
    replay = Replay(cloud, iphone)
    [google] = (await cloud.account(iphone))["identities"]
    # The Google identity of sign-in.json, which the example removes.
    [theirs] = {
        identity["id"]
        for step in example("sign-in.json")
        for identity in step.get("message", {}).get("identities", [])
    }
    replay.known[theirs] = google["id"]

    async def pixel_signed_out() -> None:
        refreshed = await cloud.refresh(family.owner["refresh_token"])
        assert refreshed.status_code == 400
        assert refreshed.json()["error"] == "invalid_grant"
        problem(await cloud.http.get("/app/v1/account", headers=bearer(family.owner)), 401)

    await replay.run("account.json", {"The Pixel 8's refresh token": pixel_signed_out})
    # Signed out of the iPhone too, at the end.
    assert (await cloud.refresh(iphone["refresh_token"])).status_code == 400


async def test_the_sign_out_example_runs_as_it_says(
    make_cloud: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store that cannot serve is PostgreSQL, which holds the session: the revocation that
    it refuses ends nothing, and the same one ends the session once it serves again (the app
    API 1.24, Signing out)."""
    outage = DatabaseOutage()
    outage.watch_api(monkeypatch)
    cloud: Cloud = await make_cloud()
    tokens = await cloud.sign_in("linh@example.com", "Linh")
    replay = Replay(cloud, tokens)

    async def cannot_serve() -> None:
        outage.cut()
        await ended(cloud.database, cloud.settings.database)

    async def serves_again() -> None:
        outage.mend()
        # The revocation refused ended nothing: the session is open still.
        await cloud.account(tokens)

    async def session_ended() -> None:
        problem(await cloud.http.get("/app/v1/account", headers=bearer(tokens)), 401)
        refreshed = await cloud.refresh(tokens["refresh_token"])
        assert refreshed.status_code == 400
        assert refreshed.json()["error"] == "invalid_grant"

    try:
        await replay.run(
            "sign-out.json",
            {
                "Linh has signed in": cannot_serve,
                "Two minutes later": serves_again,
                "The session has ended": session_ended,
            },
        )
    finally:
        outage.mend()

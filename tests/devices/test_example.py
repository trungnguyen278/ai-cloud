# SPDX-License-Identifier: MIT
"""The app API's examples of a home's devices and of the update requests
(platform/protocols/app/examples/devices.json and update-requests.json), from beginning to
end: the app's requests as it makes them, and a robot of the tests' own that connects to the
control channel, is told when it is removed, and answers the update requests, where the
examples say."""

import asyncio
import json
import uuid
from contextlib import AsyncExitStack
from typing import Any

import pytest
from app_api import Cloud, bearer
from device import Device
from link import Link, linked, served, token
from releases import publishing

from ai_cloud.devices.adapters.redis import PRESENCE_PREFIX
from ai_cloud.shared.protocols import platform_dir

pytestmark = pytest.mark.anyio

# The examples' own: the robot they set up, the server its challenges name, and Linh's home.
ROBOT = uuid.UUID("4a4ce4bd-2853-43d8-98dc-3dc06daec6e5")
SERVER = "https://cloud.example"
HOME = "01a1a592-7000-71fb-9722-9e6fccd5bf7b"


def matches(expected: Any, answered: Any) -> None:
    """``answered`` is what the example ``expected``, but for what the cloud makes up anew
    each time, and what is for logs only."""
    if isinstance(expected, dict):
        assert isinstance(answered, dict), answered
        for key in set(expected) - {"challenge", "create_time", "detail"}:
            assert key in answered, (key, answered)
            matches(expected[key], answered[key])
        assert set(answered) <= set(expected) | {"detail"}, answered
    elif isinstance(expected, list):
        assert len(expected) == len(answered), answered
        for each, other in zip(expected, answered, strict=True):
            matches(each, other)
    else:
        assert expected == answered, (expected, answered)


class Robot:
    """The example's robot: its identifier, a key of the tests' own, and its connection to
    the control channel when it has one."""

    def __init__(self, cloud: Cloud, url: str, stack: AsyncExitStack) -> None:
        self.device = Device(ROBOT)
        self._cloud = cloud
        self._url = url
        self._stack = stack
        self.link: Link | None = None
        self._signed: dict[str, str] = {}

    def sign(self, theirs: str, challenge: str) -> str:
        """Its registration in place of the example's ``theirs``, for ``challenge``: the same
        one each time the example sends ``theirs`` again."""
        if theirs not in self._signed:
            self._signed[theirs] = self.device.registration(challenge, SERVER)
        return self._signed[theirs]

    async def connect(self) -> None:
        access_token = await token(self._cloud, self.device)
        self.link = await self._stack.enter_async_context(linked(self._url, access_token))
        await self.link.open()

    async def lose_what_it_kept(self) -> None:
        """It stops, its connection with it."""
        assert self.link is not None
        await self.link.ws.close()
        self.link = None
        # Once the cloud has seen it go, as the app reading it later would.
        async with asyncio.timeout(5):
            while await self._cloud.redis("EXISTS", f"{PRESENCE_PREFIX}{ROBOT}"):
                await asyncio.sleep(0.02)


async def test_the_example_runs_as_it_says(make_cloud) -> None:
    cloud = await make_cloud(devices={"server": SERVER})
    example = json.loads(
        (platform_dir() / "app" / "examples" / "devices.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    minh = await cloud.sign_in("minh@example.com", "Minh")
    first = await cloud.create_home(linh)
    await cloud.join(minh, first, linh)
    second = await cloud.create_home(linh, name="Nhà Đà Lạt")
    # What the cloud made up, for what the example made up: its homes.
    known = {
        HOME: first["id"],
        "01a1a5c9-5e80-70e4-9678-2fc9ea0d06c7": second["id"],
    }
    tokens = {"linh": linh, "minh": minh}

    def ours(text: str) -> str:
        for theirs, mine in known.items():
            text = text.replace(theirs, mine)
        return text

    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Robot(cloud, url, stack)
        who, challenge = "linh", ""
        messages = iter(example["messages"])
        for message in messages:
            if "note" in message:
                note = message["note"]
                who = "minh" if note.startswith("Minh") else "linh"
                if "loses what it kept" in note:
                    await robot.lose_what_it_kept()
                if "connects again" in note:
                    await robot.connect()
                continue
            method, target = message["request"].split(" ", 1)
            body = message.get("message")
            if body is not None and "registration" in body:
                body = {**body, "registration": robot.sign(body["registration"], challenge)}
            answer = next(messages)
            expected = answer.get("message", {})
            if expected.get("connected") is True and robot.link is None:
                # The app reads the device until it has connected: it connects meanwhile.
                await robot.connect()
            headers = {**bearer(tokens[who]), **message.get("headers", {})}
            response = await cloud.http.request(method, ours(target), json=body, headers=headers)
            assert response.status_code == answer["status"], (target, response.text)
            if "message" in answer:
                answered = response.json()
                matches(expected, answered)
                challenge = answered.get("challenge", challenge)
            if method == "DELETE" and robot.link is not None:
                # The cloud ends its session, and the robot offers set-up.
                assert await robot.link.hear() == {"type": "bye", "reason": "revoked"}
                assert await robot.link.ended() == 1000
                robot.link = None


# What the app reads of a device's updates that the cloud adds; the device reports the rest.
CLOUDS_OWN = frozenset({"required", "notes", "actions"})
# The cloud link's request for each of the app's.
REQUESTS = {
    "installUpdate": "update.install",
    "cancelUpdate": "update.cancel",
    "configureUpdates": "update.configure",
}


class Updating:
    """The example's robot, of the cloud link 3.9, which follows its updates: what it runs
    and reports, and its connection when it has one."""

    def __init__(self, cloud: Cloud, url: str, stack: AsyncExitStack) -> None:
        self.device = Device(ROBOT)
        self._cloud = cloud
        self._url = url
        self._stack = stack
        self.link: Link | None = None
        self.software = "0.6.3"
        self.update: dict[str, Any] = {
            "channel": "stable",
            "channels": ["stable", "beta"],
            "automatic": False,
        }
        self.seq = 0
        self.noticed: list[str] = []

    async def connect(self) -> None:
        access_token = await token(self._cloud, self.device)
        self.link = await self._stack.enter_async_context(linked(self._url, access_token))
        self.seq = 0
        described = {"kind": "robot", "model": "concept-v0", "software": self.software}
        await self.link.open(protocol="3.9", device=described, update=self.update)

    async def switch_off(self) -> None:
        assert self.link is not None
        await self.link.ws.close()
        self.link = None
        async with asyncio.timeout(5):
            while await self._cloud.redis("EXISTS", f"{PRESENCE_PREFIX}{ROBOT}"):
                await asyncio.sleep(0.02)

    async def hear(self) -> dict[str, Any]:
        """The cloud's next message, past its notices, which the robot keeps."""
        assert self.link is not None
        while (message := await self.link.hear())["type"] == "update.notice":
            self.noticed.append(message["version"])
        return message

    async def say(self, message: dict[str, Any]) -> None:
        """Say ``message``, numbered, once the cloud has handled it."""
        assert self.link is not None
        self.seq += 1
        await self.link.say({**message, "seq": self.seq})
        async with asyncio.timeout(5):
            while True:
                await self.link.say({"type": "ping", "received": 0})
                if (await self.hear())["received"] >= self.seq:
                    return
                await asyncio.sleep(0.01)

    async def report(self, update: dict[str, Any], **fields: Any) -> None:
        self.update = update
        await self.say({"type": "device.changed", "update": update, **fields})


def reported(shown: dict[str, Any]) -> dict[str, Any]:
    """What the robot reports, of the updates that the app reads."""
    return {name: value for name, value in shown.items() if name not in CLOUDS_OWN}


async def test_the_update_requests_example_runs_as_it_says(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = await publishing(make_cloud, monkeypatch, devices={"device_answer_timeout": 0.5})
    example = json.loads(
        (platform_dir() / "app" / "examples" / "update-requests.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    robot_id = str(ROBOT)
    etags: set[str] = set()
    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Updating(cloud, url, stack)
        await cloud.add_device(linh, home, robot.device, name="Bi")
        await robot.connect()
        # The cloud tells it of 0.8.0, which stable offers it: it reads stable.json, and
        # reports it.
        assert robot.link is not None
        notice = await robot.link.hear()
        assert notice == {
            "type": "update.notice",
            "seq": 1,
            "channel": "stable",
            "version": "0.8.0",
        }
        await robot.report({**robot.update, "available": "0.8.0"})
        restarts = False
        messages = iter(example["messages"])
        for message in messages:
            if "note" in message:
                restarts = restarts or "restarts into" in message["note"]
                if "switched off" in message["note"]:
                    await robot.switch_off()
                continue
            method, target = message["request"].split(" ", 1)
            assert robot_id in target
            answer = next(messages)
            expected = dict(answer.get("message", {}))
            code = expected.get("type", "").rsplit("/", 1)[-1]
            if restarts:
                # Into the version it installed, which it no longer reports as available.
                await robot.switch_off()
                robot.software, robot.update = expected["software"], reported(expected["update"])
                await robot.connect()
                restarts = False
            elif robot.link is None and code != "device_not_connected":
                await robot.connect()
            if method == "GET" and reported(expected["update"]) != robot.update:
                # What the robot reported meanwhile.
                await robot.report(reported(expected["update"]))
            body = message.get("message")
            asking = asyncio.create_task(
                cloud.http.request(
                    method, target.replace(HOME, home["id"]), json=body, headers=bearer(linh)
                )
            )
            if method == "POST" and code != "device_not_connected":
                heard = await robot.hear()
                assert (
                    heard
                    == {"type": REQUESTS[target.rsplit(":", 1)[1]], "seq": heard["seq"]} | body
                )
                if answer["status"] == 200:
                    await robot.report(reported(expected["update"]), reply_to=heard["seq"])
                elif answer["status"] == 409:
                    refusal = {"type": "error", "reply_to": heard["seq"], "code": code}
                    await robot.say(refusal | {"message": "the robot refuses"})
                # Otherwise it does not answer in time.
            response = await asking
            assert response.status_code == answer["status"], (target, response.text)
            if "etag" in expected:
                # The device's etag does not change.
                etags.add(response.json()["etag"])
                del expected["etag"]
            if expected:
                answered = response.json()
                answered.pop("etag", None)
                matches(expected, answered)
    assert len(etags) == 1
    # A check every interval may tell it of beta's release once it follows beta, before it
    # reports it.
    assert robot.noticed in ([], ["0.9.0-beta.2"])

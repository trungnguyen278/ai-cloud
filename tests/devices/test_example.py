# SPDX-License-Identifier: MIT
"""The app API's examples of a home's devices, of their updates, of the update requests, of
opening set-up and of a held device (platform/protocols/app/examples/devices.json,
updates.json, update-requests.json, setup-open.json and held.json), from beginning to end: the
app's requests as it makes them, and a robot of the tests' own that connects to the control
channel, is told when it is removed or must update, answers the update requests and the
request to open set-up, and asks for its token with a registration of another home, where the
examples say; and the cloud link's example of a device that must
update (platform/protocols/cloud/examples/update-required.json), whose hellos the cloud
refuses until it runs a version that the cloud allows."""

import asyncio
import json
import uuid
from contextlib import AsyncExitStack
from typing import Any

import pytest
from app_api import Cloud, bearer, problem
from device import Device
from examples import unaccounted
from link import Link, hello, linked, served, token
from releases import publishing

from ai_cloud.devices.adapters.redis import PRESENCE_PREFIX
from ai_cloud.devices.api import LINK_VERSION, RELAY_RATE_PREFIX
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.protocols import platform_dir
from ai_cloud.updates.api import Updates

pytestmark = pytest.mark.anyio

# The examples' own: the robot they set up, the server its challenges name, and Linh's home.
ROBOT = uuid.UUID("4a4ce4bd-2853-43d8-98dc-3dc06daec6e5")
SERVER = "https://cloud.example"
HOME = "01a1a592-7000-71fb-9722-9e6fccd5bf7b"
# The lowest of the updates example: nothing below 0.7.0 for a concept-v0 robot.
LOWEST = ("robot", "concept-v0", "0.7.0")

# Set-up runs between the app and a device over Bluetooth LE, and the cloud is no party to
# it: what the cloud takes of it, the registration, is in devices.json, replayed below.
SET_UP = "Set-up runs between the app and a device, without the cloud."
LEFT_OUT = {"errors.json": SET_UP, "session.json": SET_UP, "wifi-change.json": SET_UP}


def test_every_set_up_example_is_left_out_with_its_reason() -> None:
    assert unaccounted("setup", {}, LEFT_OUT) == []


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
    """The example's robot, of the version of the cloud link that the example names, which
    follows its updates: what it runs and reports, and its connection when it has one."""

    def __init__(self, cloud: Cloud, url: str, stack: AsyncExitStack, protocol: str) -> None:
        self.device = Device(ROBOT)
        self._cloud = cloud
        self._url = url
        self._stack = stack
        self._protocol = protocol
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
        await self.link.open(**self._hello())

    async def refused(self) -> None:
        """Say its hello, which the cloud refuses: it must update first."""
        async with linked(self._url, await token(self._cloud, self.device)) as link:
            await link.say(hello(**self._hello()))
            assert await link.hear() == {"type": "bye", "reason": "update_required"}
            assert await link.ended() == 1000

    def _hello(self) -> dict[str, Any]:
        """What its hello says that differs from the tests' own."""
        described = {"kind": "robot", "model": "concept-v0", "software": self.software}
        return {"protocol": self._protocol, "device": described, "update": self.update}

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


def reported(update: dict[str, Any]) -> dict[str, Any]:
    """What the robot reports, of the updates that the app reads."""
    return {name: value for name, value in update.items() if name not in CLOUDS_OWN}


async def allow_from(cloud: Cloud, lowest: tuple[str, str, str]) -> None:
    """Allow nothing below ``lowest`` (kind, model, software), as an operator's ai-cloud
    lowest sets it."""
    engine = create_engine(cloud.database, cloud.settings.database, "ai-cloud tests")
    try:
        await Updates(engine, link=LINK_VERSION).set_software(*lowest)
    finally:
        await engine.dispose()


def shown(messages: list[dict[str, Any]], start: int) -> dict[str, Any]:
    """The device as the example's first read of it from ``start`` shows it."""
    return next(
        each["message"]
        for each in messages[start:]
        if each.get("status") == 200 and "software" in each.get("message", {})
    )


async def test_the_updates_example_runs_as_it_says(
    make_cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    cloud = await publishing(make_cloud, monkeypatch)
    example = json.loads(
        (platform_dir() / "app" / "examples" / "updates.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    await allow_from(cloud, LOWEST)
    robot_id = str(ROBOT)
    etags: set[str] = set()
    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Updating(cloud, url, stack, example["cloud_link"][robot_id])
        await cloud.add_device(linh, home, robot.device, name="Bi")
        messages = example["messages"]
        for position, message in enumerate(messages):
            if "request" not in message:
                continue
            method, target = message["request"].split(" ", 1)
            assert method == "GET" and robot_id in target
            answer = messages[position + 1]
            expected = dict(answer["message"])
            # Its latest hello reports what the read shows, and the cloud refuses it until
            # it runs a version that the cloud allows.
            robot.software, robot.update = expected["software"], reported(expected["update"])
            await (robot.connect() if expected["connected"] else robot.refused())
            response = await cloud.http.get(target.replace(HOME, home["id"]), headers=bearer(linh))
            assert response.status_code == answer["status"], response.text
            # The device's etag does not change.
            answered = response.json()
            etags.add(answered.pop("etag"))
            del expected["etag"]
            matches(expected, answered)
    assert len(etags) == 1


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
        robot = Updating(cloud, url, stack, example["cloud_link"][robot_id])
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
        # The requests that the robot did not answer in time, which it answers late.
        unanswered: list[int] = []
        messages = example["messages"]
        position = 0
        while position < len(messages):
            message = messages[position]
            position += 1
            if "note" in message:
                if any(said in message["note"] for said in ("switched off", "restarts into")):
                    await robot.switch_off()
                continue
            method, target = message["request"].split(" ", 1)
            assert robot_id in target
            answer = messages[position]
            position += 1
            expected = dict(answer.get("message", {}))
            code = expected.get("type", "").rsplit("/", 1)[-1]
            if robot.link is None and code != "device_not_connected":
                # It connects again, running what the example's next read of it shows: the
                # version that it installed meanwhile, which it no longer reports as
                # available.
                again = shown(messages, position - 1)
                robot.software, robot.update = again["software"], reported(again["update"])
                await robot.connect()
            if method == "GET" and reported(expected["update"]) != robot.update:
                # What the robot reported meanwhile, or its late answer.
                late = {"reply_to": unanswered.pop()} if unanswered else {}
                await robot.report(reported(expected["update"]), **late)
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
                else:
                    # It does not answer in time.
                    unanswered.append(heard["seq"])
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
    # Each request that the robot did not answer in time, it answered late.
    assert not unanswered
    # A check every interval may tell it of beta's release once it follows beta, before it
    # reports it.
    assert robot.noticed in ([], ["0.9.0-beta.2"])


class Opening(Updating):
    """The robot of the example of opening set-up, which reports no updates, as the cloud
    link's setup-open.json has it, and whether set-up is open on it."""

    def __init__(self, cloud: Cloud, url: str, stack: AsyncExitStack, protocol: str) -> None:
        super().__init__(cloud, url, stack, protocol)
        self.software = "0.10.0"
        self.setup = False

    def _hello(self) -> dict[str, Any]:
        described = {"kind": "robot", "model": "concept-v0", "software": self.software}
        return {"protocol": self._protocol, "device": described, "setup": {"open": self.setup}}


async def test_the_setup_open_example_runs_as_it_says(make_cloud) -> None:
    """The app's example of a request to open set-up: Linh reads her robot, asks it to open
    set-up, and again once the answer is lost, reads it once it has set up its new network
    and connected again, and is told that it is not connected once it has lost its network
    (the app API 1.19, Opening set-up). The robot answers as the cloud link's
    setup-open.json has it."""
    cloud = await make_cloud(devices={"device_answer_timeout": 0.5})
    example = json.loads(
        (platform_dir() / "app" / "examples" / "setup-open.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    robot_id = str(ROBOT)
    etags: set[str] = set()
    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Opening(cloud, url, stack, example["cloud_link"][robot_id])
        await cloud.add_device(linh, home, robot.device, name="Bi")
        await robot.connect()
        messages = example["messages"]
        for position, message in enumerate(messages):
            if "note" in message:
                if "reconnects through the new network" in message["note"]:
                    # Set-up closed, and the robot connects again, with a hello that says so.
                    await robot.switch_off()
                    robot.setup = False
                    await robot.connect()
                if "loses its network" in message["note"]:
                    await robot.switch_off()
                continue
            if "request" not in message:
                continue
            method, target = message["request"].split(" ", 1)
            assert robot_id in target
            answer = messages[position + 1]
            expected = dict(answer["message"])
            asking = asyncio.create_task(
                cloud.http.request(method, target.replace(HOME, home["id"]), headers=bearer(linh))
            )
            if method == "POST" and answer["status"] == 200:
                heard = await robot.hear()
                assert heard == {"type": "setup.open", "seq": heard["seq"]}
                robot.setup = True
                await robot.say(
                    {"type": "device.changed", "reply_to": heard["seq"], "setup": {"open": True}}
                )
            response = await asking
            assert response.status_code == answer["status"], (target, response.text)
            answered = response.json()
            if "etag" in expected:
                # The device's etag does not change.
                etags.add(answered.pop("etag"))
                del expected["etag"]
            matches(expected, answered)
    assert len(etags) == 1


class Lost(Updating):
    """The robot of the example of a held device, which reports neither its updates nor its
    set-up, as held.json shows it."""

    def __init__(self, cloud: Cloud, url: str, stack: AsyncExitStack, protocol: str) -> None:
        super().__init__(cloud, url, stack, protocol)
        self.software = "0.11.0"

    def _hello(self) -> dict[str, Any]:
        described = {"kind": "robot", "model": "concept-v0", "software": self.software}
        return {"protocol": self._protocol, "device": described}


async def test_the_held_example_runs_as_it_says(make_cloud) -> None:
    """The app's example of a held device: Linh's robot, which lost its data, signs a
    registration for her son's home, which the cloud refuses, and is held when it asks for a
    token with it; she reads it held, confirms it, and again once the answer is lost, then
    reads it connected, once it has asked again (the app API 1.21, Confirming a held device;
    the cloud link 3.17, Held for its home)."""
    cloud = await make_cloud()
    example = json.loads(
        (platform_dir() / "app" / "examples" / "held.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    son = await cloud.sign_in("nam@example.com", "Nam")
    his = await cloud.create_home(son, name="Nhà Nam")
    robot_id = str(ROBOT)
    etags: set[str] = set()
    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Lost(cloud, url, stack, example["cloud_link"][robot_id])
        await cloud.add_device(linh, home, robot.device, name="Bi")
        await robot.connect()
        messages = example["messages"]
        for position, message in enumerate(messages):
            if "note" in message:
                if "recreated its data partition" in message["note"]:
                    await robot.switch_off()
                    issued = await cloud.challenge(son, his)
                    signed = robot.device.registration(issued["challenge"], issued["server"])
                    problem(await cloud.register(son, his, signed), 409, "device_taken")
                    asked = await cloud.device_token(robot.device.assertion(cloud.token_endpoint))
                    assert asked.status_code == 400, asked.text
                    assert asked.json()["error"] == "authorization_pending"
                if "names the registration that she confirmed" in message["note"]:
                    await robot.connect()
                continue
            if "request" not in message:
                continue
            method, target = message["request"].split(" ", 1)
            assert robot_id in target
            answer = messages[position + 1]
            expected = dict(answer["message"])
            response = await cloud.http.request(
                method, target.replace(HOME, home["id"]), headers=bearer(linh)
            )
            assert response.status_code == answer["status"], (target, response.text)
            answered = response.json()
            # The device's etag does not change.
            etags.add(answered.pop("etag"))
            del expected["etag"]
            matches(expected, answered)
    assert len(etags) == 1


async def test_the_relay_rates_example_runs_as_it_says(make_cloud) -> None:
    """The app's example of the rates of the requests relayed: Minh's app asks the robot to
    open set-up ten times at once, which spends his account's relay_rate, so the next request
    gets 429 with Retry-After and reaches nothing; he reads the robot, and once his rate has
    room again, the cloud relays the request (the app API 1.22, How often a device is
    asked). The robot answers as the cloud link's setup-open.json has it."""
    cloud = await make_cloud()
    example = json.loads(
        (platform_dir() / "app" / "examples" / "relay-rates.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    minh = await cloud.sign_in("minh@example.com", "Minh")
    await cloud.join(minh, home, linh)
    robot_id = str(ROBOT)
    etags: set[str] = set()
    async with served(cloud) as url, AsyncExitStack() as stack:
        robot = Opening(cloud, url, stack, example["cloud_link"][robot_id])
        robot.setup = True
        await cloud.add_device(linh, home, robot.device, name="Bi")
        await robot.connect()
        messages = example["messages"]
        requests = [message for message in messages if "request" in message]
        # Ten requests at once, each relayed, and answered with the code that it shows.
        target = requests[0]["request"].split(" ", 1)[1].replace(HOME, home["id"])
        asking = [
            asyncio.create_task(cloud.http.post(target, headers=bearer(minh))) for _ in range(10)
        ]
        heard = [await robot.hear() for _ in asking]
        for each in heard:
            assert each == {"type": "setup.open", "seq": each["seq"]}
            await robot.say(
                {"type": "device.changed", "reply_to": each["seq"], "setup": {"open": True}}
            )
        assert [response.status_code for response in await asyncio.gather(*asking)] == [200] * 10
        last = max(each["seq"] for each in heard)
        for position, message in enumerate(messages):
            if "note" in message and "Set-up closes" in message["note"]:
                robot.setup = False
                await robot.say({"type": "device.changed", "setup": {"open": False}})
                # Long after Retry-After, when the account's rate has room again.
                await cloud.redis("DEL", *await cloud.redis("KEYS", RELAY_RATE_PREFIX + "*"))
            if "request" not in message:
                continue
            method, target = message["request"].split(" ", 1)
            assert robot_id in target
            answer = messages[position + 1]
            expected = dict(answer["message"])
            asking = asyncio.create_task(
                cloud.http.request(method, target.replace(HOME, home["id"]), headers=bearer(minh))
            )
            if method == "POST" and answer["status"] == 200:
                said = await robot.hear()
                # Nothing reached the robot since its tenth.
                assert said == {"type": "setup.open", "seq": last + 1}
                robot.setup = True
                await robot.say(
                    {"type": "device.changed", "reply_to": said["seq"], "setup": {"open": True}}
                )
            response = await asking
            assert response.status_code == answer["status"], (target, response.text)
            for name, value in answer.get("headers", {}).items():
                assert response.headers[name] == value
            answered = response.json()
            if "etag" in expected:
                # The device's etag does not change.
                etags.add(answered.pop("etag"))
                del expected["etag"]
            matches(expected, answered)
    assert len(etags) == 1


async def test_the_update_required_example_runs_as_it_says(make_cloud) -> None:
    """The cloud link's example of a device below the lowest software that the cloud allows
    (platform/protocols/cloud/examples/update-required.json): the cloud refuses its hellos,
    and keeps what they report, until it runs a version that the cloud allows; meanwhile the
    app reads that it must update."""
    cloud = await make_cloud()
    example = json.loads(
        (platform_dir() / "cloud" / "examples" / "update-required.json").read_text(encoding="utf-8")
    )
    linh = await cloud.sign_in("linh@example.com", "Linh")
    home = await cloud.create_home(linh)
    await allow_from(cloud, LOWEST)
    robot = Device(ROBOT)
    await cloud.add_device(linh, home, robot, name="Bi")
    target = f"/app/v1/homes/{home['id']}/devices/{ROBOT}"
    steps = [step for step in example["messages"] if "from" in step]
    async with served(cloud) as url:
        # Each hello on a connection of its own, as the device says it, and the cloud's
        # answer to it.
        for said, answer in zip(steps[::2], steps[1::2], strict=True):
            assert (said["from"], answer["from"]) == ("device", "cloud")
            told, expected = said["message"], answer["message"]
            refused = expected["type"] == "bye"
            async with linked(url, await token(cloud, robot)) as link:
                await link.say(told)
                heard = await link.hear()
                if refused:
                    assert heard == expected
                    assert await link.ended() == 1000
                else:
                    # The example's cloud holds conversations, which this one does not yet
                    # (the protocol's Implemented): its hello says so.
                    assert heard["conversations"] is False
                    # The session and the time are the cloud's own.
                    ours = {name: heard[name] for name in ("session", "time")}
                    assert heard | {"conversations": True} == expected | ours
            response = await cloud.http.get(target, headers=bearer(linh))
            assert response.status_code == 200, response.text
            read = response.json()
            # What the hello reported, which the cloud kept, and whether it must update.
            assert read["software"] == told["device"]["software"]
            assert reported(read["update"]) == told["update"]
            assert read["update"]["required"] is refused

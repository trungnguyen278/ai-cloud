# SPDX-License-Identifier: MIT
"""The agent process, whole: ``ai-cloud agent`` in a process of its own, registered with a
LiveKit server on this machine, holds the conversations of robots that join as ai-robot does
(tests/robot.py), with the echo engine, and with a model's; and it stops as an update has it
stop."""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conversation_rows import added
from gemini import activity, called, content, ended, live_api, used, voice
from livekit import api, rtc
from robot import RATE, SOON, Robot, joined, loud, silence, tone
from rooms import KEY, KEYS, SECRET, Server, livekit_server
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.conversation.adapters.gemini import VOICE_RATE
from ai_cloud.conversation.adapters.postgres import PostgresStore
from ai_cloud.conversation.api import GEMINI_API_KEY_ENV, NO_MODEL
from ai_cloud.conversation.domain.model import Conversation
from ai_cloud.conversation.service.agent import now
from ai_cloud.conversation.service.metering import budget_of
from ai_cloud.conversation.settings import ConversationSettings
from ai_cloud.devices.api import EndReason, device_identity
from ai_cloud.entry import health
from ai_cloud.entry.agent import APPLICATION_NAME
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import default_config_dir, load_config
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.livekit import LiveKit
from ai_cloud.shared.protocols import protocol_schema

pytestmark = pytest.mark.anyio

# Seconds the process may take to register, or to stop, on a slow CI machine.
STARTUP = 60.0
# The agents' leave_timeout, longer than a conversation's process takes to begin.
LEAVE = 4
WINDOWS = sys.platform == "win32"
SPOKEN = tone(0.5)
# What ends a speech for the echo, and more.
PAUSE = silence(1)
# Why a device ends its conversation (the cloud link, Ending).
IDLE = "idle"
MODEL_KEY = "a-key-of-the-tests"


@dataclass
class Agent:
    """An agent process, and what its conversations are made with."""

    process: subprocess.Popen[bytes]
    settings: CloudSettings
    log: Path
    database: str

    def tell(self) -> None:
        """Tell it to stop."""
        self.process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGTERM)

    def rest(self) -> None:
        """Return once no process begins to wait for a conversation. LiveKit Agents stops one
        that does with a signal it may not heed yet, and logs its end as an error."""
        deadline = time.monotonic() + STARTUP
        while True:
            said = self.log.read_text(encoding="utf-8")
            if said.count('"initializing process"') == said.count('"process initialized"'):
                return
            assert time.monotonic() < deadline, said[-2000:]
            time.sleep(0.1)

    def records(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]


@contextlib.contextmanager
def agent_process(
    folder: Path, server: Server, database: str, name: str, model: tuple[str, Path] | None = None
) -> Iterator[Agent]:
    """An agent registered with ``server`` as ``name``, for the block's length: LiveKit sends
    a conversation to any of those that share a name. ``model`` is where its model's API is, and
    the authority of that one's certificate; without it, the agent has no key."""
    url, authority = model or ("https://127.0.0.1:1", None)
    config = Path(shutil.copytree(default_config_dir(), folder / "config"))
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    (config / "local.toml").write_text(
        f'[livekit]\nurl = "{server.url}"\napi_url = "{server.api_url}"\n'
        f"[agent]\nport = {port}\nidle_processes = 2\nmax_conversations = 4\n"
        f'[conversation]\nagent_name = "{name}"\nleave_timeout = {LEAVE}\n'
        # Time for the test to answer the engine's stop, on a slow machine: under engine_timeout.
        f'[conversation.gemini]\nurl = "{url}"\ncount_timeout = 4\n'
        '[logging]\nformat = "json"\n',
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "ai_cloud", "agent", "--environment", "development"]
    log = folder / "agent.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [*command, "--config-dir", str(config)],
            env={
                **os.environ,
                "AI_CLOUD_DATABASE_URL": database,
                "AI_CLOUD_LIVEKIT_API_KEY": KEY,
                "AI_CLOUD_LIVEKIT_API_SECRET": SECRET,
                GEMINI_API_KEY_ENV: "" if model is None else MODEL_KEY,
                **({} if authority is None else {"SSL_CERT_FILE": str(authority)}),
            },
            stderr=output,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0,
        )
    settings = CloudSettings.from_config(load_config("development", config))
    try:
        deadline = time.monotonic() + STARTUP
        while True:
            try:
                health.check_agent(settings)
                break
            except health.Unhealthy as error:
                said = log.read_text(encoding="utf-8", errors="replace")[-2000:]
                assert process.poll() is None, said
                assert time.monotonic() < deadline, f"{error}: {said}"
                time.sleep(0.1)
        yield Agent(process, settings, log, database)
    finally:
        process.terminate()
        try:
            process.wait(STARTUP)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    with livekit_server(tmp_path_factory.mktemp("livekit") / "livekit.log") as running:
        yield running


@pytest.fixture(scope="module")
def agent(
    tmp_path_factory: pytest.TempPathFactory, server: Server, postgres_url: str
) -> Iterator[Agent]:
    folder = tmp_path_factory.mktemp("agent")
    with agent_process(folder, server, postgres_url, "conversation") as running:
        yield running
        running.rest()
        # Nothing went wrong in any of the tests' conversations; and no token, secret or
        # password is in a log (SEC-5): every JSON Web Token begins with the same letters.
        assert running.process.poll() is None
    records = running.records()
    # Python loses the exit code of a process that ends just as another starts, and gives 255:
    # ``Process.start`` looks at every other's, in a thread of its own, as LiveKit Agents
    # waits for it in another (multiprocessing, popen_forkserver.py).
    unexpected = [
        each
        for each in records
        if logging.getLevelNamesMapping()[each["level"]] > logging.INFO
        and each.get("exit_code") != 255
    ]
    # But that it says back what it hears.
    assert [each["message"] for each in unexpected] == [NO_MODEL], unexpected
    said = running.log.read_text(encoding="utf-8")
    assert "eyJ" not in said
    assert SECRET not in said
    assert postgres_url not in said


class Cloud:
    """What the api and the worker do around the agent: the conversations' rows, and their
    rooms."""

    def __init__(self, engine: AsyncEngine, livekit: LiveKit, agent_name: str) -> None:
        self.livekit = livekit
        self._engine = engine
        self._store = PostgresStore(engine)
        self._agent_name = agent_name

    async def opened(self) -> Conversation:
        """A conversation under way, in a room that the agent is sent to."""
        conversation = await added(self._store)
        await self.send_agent(str(conversation.id))
        return conversation

    async def send_agent(self, room: str) -> None:
        await self.livekit.open_room(room, agent=self._agent_name)

    async def end(self, conversation: Conversation, reason: str) -> bool:
        async with self._store.transaction() as store:
            return await store.end(conversation.id, reason, now())

    async def ended_already(self) -> Conversation:
        """A conversation that ended, in a room that no agent was sent to."""
        conversation = await added(self._store)
        assert await self.end(conversation, IDLE)
        await self.livekit.open_room(str(conversation.id))
        return conversation

    async def why(self, conversation: Conversation) -> str | None:
        async with self._store.transaction() as store:
            found = await store.conversation(conversation.id)
        assert found is not None
        return found.end_reason

    async def ended(self, conversation: Conversation, within: float = SOON) -> str | None:
        """Why ``conversation`` ended, once it did."""
        async with asyncio.timeout(within):
            while (reason := await self.why(conversation)) is None:
                await asyncio.sleep(0.05)
        return reason

    async def spent(self, settings: ConversationSettings, before: Decimal = Decimal(0)) -> Decimal:
        """What the day took of its budget, once it took more than ``before``."""
        day = budget_of(settings).day(now())
        async with asyncio.timeout(SOON):
            while True:
                async with self._store.transaction() as store:
                    if (spent := (await store.spending(day)).spent) > before:
                        return spent
                await asyncio.sleep(0.05)

    async def connections(self) -> int:
        """How many of the database's connections the agent's processes hold."""
        async with self._engine.connect() as database:
            held = await database.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"),
                {"name": APPLICATION_NAME},
            )
        assert held is not None
        return held

    async def closed(self, room: str) -> None:
        """Return once ``room`` is closed."""
        async with asyncio.timeout(SOON):
            while await self.livekit.open_rooms([room]):
                await asyncio.sleep(0.05)

    @contextlib.asynccontextmanager
    async def robot(self, conversation: Conversation, kept: bytes = PAUSE) -> AsyncIterator[Robot]:
        """The robot of ``conversation``, in its room, which kept ``kept`` until its agent
        came."""
        token = self.livekit.token(
            str(conversation.id), device_identity(conversation.device_id), data=True
        )
        async with joined(Robot(kept), self.livekit.url, token) as robot:
            yield robot


@contextlib.asynccontextmanager
async def cloud_of(agent: Agent) -> AsyncIterator[Cloud]:
    engine = create_engine(agent.database, agent.settings.database, "ai-cloud tests")
    livekit = LiveKit(agent.settings.livekit, KEYS)
    try:
        yield Cloud(engine, livekit, agent.settings.conversation.agent_name)
    finally:
        await livekit.aclose()
        await engine.dispose()


@pytest.fixture
async def cloud(agent: Agent, database: str) -> AsyncIterator[Cloud]:
    async with cloud_of(agent) as cloud:
        yield cloud


async def told(robot: Robot, *types: str) -> list[dict[str, Any]]:
    """The next messages to ``robot``, which are of ``types``, each as the protocol has it."""
    schema = protocol_schema("cloud", "from_agent")
    messages = [await robot.told() for _ in types]
    assert [each["type"] for each in messages] == list(types)
    assert [schema.problem(each) for each in messages] == [None] * len(types)
    return messages


ANSWERED = ("turn.start", "turn.speech_end", "response.start", "response.end")


async def test_a_conversation_from_the_wake_word_to_its_end(agent: Agent, cloud: Cloud) -> None:
    conversation = await cloud.opened()
    async with cloud.robot(conversation, kept=SPOKEN) as robot:
        # The first speech goes on as the agent comes.
        await robot.hear(SPOKEN + PAUSE)
        start, speech_end, response, response_end = await told(robot, *ANSWERED)
        assert speech_end["turn"] == start["turn"] == response["turn"]
        assert response["language"] == "vi"
        assert response_end["response"] == response["response"]
        await asyncio.sleep(0.5)
        assert loud(bytes(robot.played)) == pytest.approx(1, abs=0.2)
        # The person speaks over the next answer, and the robot, which hears them first,
        # stops it: the agent says nothing more of it.
        robot.played.clear()
        speaking = asyncio.create_task(robot.hear(tone(3) + PAUSE))
        [_, _, response] = await told(robot, *ANSWERED[:3])
        await speaking
        async with asyncio.timeout(SOON):
            while loud(bytes(robot.played)) < 0.3:
                await asyncio.sleep(0.02)
        await robot.say(
            json.dumps({"type": "response.interrupted", "response": response["response"]})
        )
        await asyncio.sleep(1)
        assert robot.messages.empty()
        assert loud(bytes(robot.played)) < 1.5
        # It goes on.
        await robot.hear(SPOKEN + PAUSE)
        await told(robot, *ANSWERED)
        assert await cloud.why(conversation) is None
        assert await cloud.connections() == 0
        # The device ends it, and leaves; the worker then closes the room.
        assert await cloud.end(conversation, IDLE)
    await cloud.livekit.close_room(str(conversation.id))
    await asyncio.sleep(0.5)
    assert await cloud.why(conversation) == IDLE
    health.check_agent(agent.settings)


async def test_a_model_holds_the_conversations_where_there_is_a_key(
    tmp_path: Path, server: Server, postgres_url: str, database: str
) -> None:
    """From the robot's microphone to the model, and from the model to the robot's speaker,
    until the person's goodbye; and what the model says that it took, to the day's budget."""
    async with live_api(tmp_path) as model:
        live, certificate = model
        with agent_process(
            tmp_path, server, postgres_url, "modelled", (live.url, certificate)
        ) as agent:
            async with cloud_of(agent) as cloud:
                conversation = await cloud.opened()
                async with cloud.robot(conversation, kept=SPOKEN) as robot:
                    session = await live.session()
                    assert session.key == MODEL_KEY
                    await robot.hear(SPOKEN + PAUSE)
                    assert loud(session.sound) == pytest.approx(1, abs=0.2)
                    answer = tone(1, VOICE_RATE)
                    over = used(
                        ended(),
                        promptTokensDetails={"AUDIO": 100},
                        responseTokensDetails={"AUDIO": 25},
                    )
                    await session.say(activity("START"), activity("END"), voice(answer), over)
                    await told(robot, *ANSWERED)
                    # 100 at $3 for a million, and 25 at $12.
                    settings = agent.settings.conversation
                    first = await cloud.spent(settings)
                    assert first == Decimal("0.0006")
                    await asyncio.sleep(0.5)
                    assert loud(bytes(robot.played)) == pytest.approx(1, abs=0.2)
                    await session.say(
                        activity("START"), activity("END"), called("end_conversation")
                    )
                    # The engine stops that turn as it closes, for its count: 200 more, at $3.
                    assert await session.told() == {"clientContent": {"turnComplete": False}}
                    goodbye = used(ended(), promptTokensDetails={"AUDIO": 200})
                    await session.say(content(interrupted=True), goodbye)
                    assert await cloud.ended(conversation) == "user"
                    assert await cloud.spent(settings, first) == Decimal("0.0012")
                await cloud.livekit.close_room(str(conversation.id))
            agent.rest()
            # Said once the engine let go of its model, up to count_timeout after the end.
            async with asyncio.timeout(SOON):
                while "the day's use of the models" not in agent.log.read_text(encoding="utf-8"):
                    await asyncio.sleep(0.05)
            said = agent.log.read_text(encoding="utf-8")
            assert MODEL_KEY not in said
            assert NO_MODEL not in said


async def test_the_sound_of_another_in_the_room_does_not_come_to_it(cloud: Cloud) -> None:
    conversation = await cloud.opened()
    token = cloud.livekit.token(str(conversation.id), "person-1", data=True)
    async with (
        cloud.robot(conversation) as robot,
        joined(Robot(), cloud.livekit.url, token) as person,
    ):
        for _ in range(50):
            await person.source.capture_frame(rtc.AudioFrame(tone(0.02), RATE, 1, RATE // 50))
        await robot.hear(SPOKEN + PAUSE)
        await told(robot, *ANSWERED)
        assert robot.listened.is_set() and not person.listened.is_set()
    assert await cloud.end(conversation, IDLE)
    await cloud.livekit.close_room(str(conversation.id))


async def test_conversations_are_held_beside_each_other(cloud: Cloud) -> None:
    first, second = await cloud.opened(), await cloud.opened()
    async with (
        cloud.robot(first) as one,
        cloud.robot(second) as other,
        asyncio.TaskGroup() as speaking,
    ):
        speaking.create_task(one.hear(tone(1) + PAUSE))
        speaking.create_task(other.hear(tone(1) + PAUSE))
        assert (await told(one, *ANSWERED))[0] != (await told(other, *ANSWERED))[0]
    for conversation in (first, second):
        assert await cloud.end(conversation, IDLE)
        await cloud.livekit.close_room(str(conversation.id))


async def test_it_holds_as_many_as_it_says_and_no_more(
    tmp_path: Path, server: Server, database: str
) -> None:
    """LiveKit offers it none past a load of its own, which it reaches with its last one, and
    not before it."""
    with agent_process(tmp_path, server, database, "as-many") as agent:
        async with cloud_of(agent) as cloud, contextlib.AsyncExitStack() as robots:
            held: list[Conversation] = []
            for _ in range(agent.settings.agent.max_conversations):
                held.append(await cloud.opened())
                robot = await robots.enter_async_context(cloud.robot(held[-1]))
                async with asyncio.timeout(SOON):
                    while not robot.room.remote_participants:
                        await asyncio.sleep(0.05)
                # It tells LiveKit its load every 1.5 s (worker.py, UPDATE_STATUS_INTERVAL).
                await asyncio.sleep(2)
            assert not await _with_agent(cloud, await cloud.opened())
            for conversation in held:
                await cloud.livekit.close_room(str(conversation.id))


async def test_a_conversation_whose_room_closes_under_it_ends(cloud: Cloud) -> None:
    conversation = await cloud.opened()
    async with cloud.robot(conversation) as robot:
        await robot.hear(SPOKEN + PAUSE)
        await told(robot, *ANSWERED)
        await cloud.livekit.close_room(str(conversation.id))
        assert await cloud.ended(conversation) == EndReason.ERROR


async def test_a_room_whose_conversation_is_no_more_is_closed(cloud: Cloud) -> None:
    """LiveKit made it after an opening gave it up: its ``empty_timeout`` is minutes away."""
    room = str(uuid.uuid7())
    await cloud.send_agent(room)
    await cloud.closed(room)


async def test_a_room_whose_conversation_ended_is_closed_after_its_device_left(
    agent: Agent, cloud: Cloud
) -> None:
    """A device that is still there has the time to learn of the end: ``leave_timeout``."""
    conversation = await cloud.ended_already()
    room, livekit = str(conversation.id), agent.settings.livekit
    async with (
        cloud.robot(conversation) as robot,
        api.LiveKitAPI(livekit.api_url, KEY, SECRET) as server,
    ):
        while not await cloud.livekit.joined(room, device_identity(conversation.device_id)):
            await asyncio.sleep(0.05)
        started = asyncio.get_running_loop().time()
        await server.agent_dispatch.create_dispatch(
            api.CreateAgentDispatchRequest(
                room=room, agent_name=agent.settings.conversation.agent_name
            )
        )
        await asyncio.wait_for(robot.gone.wait(), SOON)
        assert asyncio.get_running_loop().time() - started >= LEAVE
    await cloud.closed(room)
    assert await cloud.why(conversation) == IDLE


@pytest.mark.skipif(WINDOWS, reason="Ctrl+Break reaches the conversations' own processes too")
@pytest.mark.parametrize("told_twice", [False, True], ids=["once", "twice"])
async def test_told_to_stop_it_takes_no_conversation_more_and_ends_those_it_holds(
    tmp_path: Path, server: Server, database: str, told_twice: bool
) -> None:
    """An update (deploy/README.md) tells it once, and waits; a second time, or past its
    ``drain_timeout``, it ends its conversations itself."""
    name = "told-twice" if told_twice else "told-once"
    with agent_process(tmp_path, server, database, name) as agent:
        async with cloud_of(agent) as cloud:
            conversation = await cloud.opened()
            async with cloud.robot(conversation) as robot:
                await robot.hear(SPOKEN + PAUSE)
                await told(robot, *ANSWERED)
                agent.tell()
                # LiveKit has it take no more: this one's room stays as it is.
                await asyncio.sleep(1)
                later = await cloud.opened()
                await robot.hear(SPOKEN + PAUSE)
                await told(robot, *ANSWERED)
                assert agent.process.poll() is None
                assert await cloud.livekit.open_rooms([str(later.id)])
                assert not await _with_agent(cloud, later)
                if told_twice:
                    agent.tell()
                    # LiveKit Agents has it end by itself for a while, then cancels it.
                    within = agent.settings.agent.stop_timeout + SOON
                    assert await cloud.ended(conversation, within) == EndReason.ERROR
                else:
                    assert await cloud.end(conversation, IDLE)
                    await cloud.livekit.close_room(str(conversation.id))
        assert await asyncio.to_thread(agent.process.wait, STARTUP) == 0
        ours = [each["message"] for each in agent.records() if each["logger"] == "ai_cloud"]
        assert ours == ["starting the agent process"]
        stopping = [each for each in agent.records() if each["logger"] == "ai_cloud.entry.agent"]
        assert [each["message"] for each in stopping] == [
            NO_MODEL,
            "the agent process stops",
            *(["the agent process ends the conversations under way"] if told_twice else []),
            "the agent process has stopped",
        ]


async def _with_agent(cloud: Cloud, conversation: Conversation) -> bool:
    """Whether an agent is in the room of ``conversation``."""
    async with cloud.robot(conversation) as robot:
        await asyncio.sleep(1)
        return bool(robot.room.remote_participants)

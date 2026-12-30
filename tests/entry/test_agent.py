# SPDX-License-Identifier: MIT
"""The agent process around LiveKit Agents: the options that it gives it, and how it stops.
tests/entry/test_agent_process.py runs it whole, against a LiveKit server."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from livekit import rtc
from livekit.agents import JobContext, JobExecutorType, JobProcess
from livekit.agents.job import JobAcceptArguments, RunningJobInfo
from livekit.protocol import agent as livekit_agent
from livekit.protocol import models
from rooms import KEYS as LIVEKIT_KEYS
from rooms import SECRET

from ai_cloud.conversation.api import GEMINI_API_KEY_ENV, NO_MODEL
from ai_cloud.entry import agent
from ai_cloud.entry.agent import (
    LOCAL_MODELS_ENV,
    NAME_OVERRIDE_ENV,
    AgentSecrets,
    agent_server,
    serve,
)
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.entry.stopping import STOP_SIGNALS
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.livekit import LiveKitKeys

DATABASE = "postgresql://cloud:hunter2@127.0.0.1:1/cloud"
LIVEKIT = {"AI_CLOUD_LIVEKIT_API_KEY": "key", "AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"}
SECRETS = AgentSecrets(DATABASE, LIVEKIT_KEYS)
# The load past which LiveKit offers a server of agents nothing more, by default ([agents]
# target_load: DefaultTargetLoad, pkg/agent/config.go, v1.14.1).
LIVEKIT_FULL = 0.7


class Server:
    """LiveKit Agents' server, as the agent uses it, with ``under_way`` conversations, which end
    when the test sets ``over``. Each test makes its own class of it, which keeps the ones
    made."""

    made: list[Server]
    under_way = 0
    # What ``run`` ends with before it is closed, if anything.
    fails: Exception | None = None
    # What ``drain`` ends with, as past its timeout.
    late: Exception | None = None

    def __init__(self, **options: Any) -> None:
        self.options = options
        self.active_jobs = [object()] * self.under_way
        self.over = asyncio.Event()
        self.closed = asyncio.Event()
        self.draining = asyncio.Event()
        self.made.append(self)

    def rtc_session(self, _entrypoint: object, *, agent_name: str) -> None:
        self.agent_name = agent_name

    async def run(self) -> None:
        if self.fails is not None:
            raise self.fails
        await self.closed.wait()

    async def drain(self) -> None:
        self.draining.set()
        if self.late is not None:
            raise self.late
        await self.over.wait()

    async def aclose(self) -> None:
        self.closed.set()


@pytest.fixture
def livekit(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[Server]]:
    """Put a ``Server`` with the changes given in LiveKit Agents' place: those made."""
    # As it was, once the test has run the agent.
    monkeypatch.setenv(LOCAL_MODELS_ENV, "1")

    def put(**changes: Any) -> list[Server]:
        made: list[Server] = []
        monkeypatch.setattr(agent, "AgentServer", type("It", (Server,), {"made": made, **changes}))
        return made

    return put


def test_the_secrets_are_read_and_checked(make_settings: Any) -> None:
    settings = make_settings()
    environ = {"AI_CLOUD_DATABASE_URL": DATABASE, **LIVEKIT}
    secrets = AgentSecrets.read(settings, environ)
    assert secrets == AgentSecrets(DATABASE, LiveKitKeys("key", "hunter2"), None)
    given = AgentSecrets.read(settings, environ | {GEMINI_API_KEY_ENV: "hunter2"})
    assert given.model_key == "hunter2"
    assert "hunter2" not in repr((secrets, given))
    for changed, problem in (
        ({"AI_CLOUD_DATABASE_URL": ""}, "AI_CLOUD_DATABASE_URL"),
        ({"AI_CLOUD_DATABASE_URL": "mysql://cloud:hunter2@db/cloud"}, "postgresql://"),
        ({"AI_CLOUD_LIVEKIT_API_SECRET": ""}, "AI_CLOUD_LIVEKIT_API_SECRET"),
        ({NAME_OVERRIDE_ENV: "hunter2"}, NAME_OVERRIDE_ENV),
    ):
        with pytest.raises(ConfigError, match=problem) as caught:
            AgentSecrets.read(settings, environ | changed)
        assert "hunter2" not in str(caught.value)
    unnamed = make_settings(livekit={"url": "", "api_url": ""})
    with pytest.raises(ConfigError, match="needs a LiveKit server"):
        AgentSecrets.read(unnamed, environ)


def test_it_registers_as_the_api_dispatches_it(
    livekit: Callable[..., list[Server]], make_settings: Any
) -> None:
    made = livekit()
    _made(make_settings(conversation={"agent_name": "another"}))
    [server] = made
    # A name, always: LiveKit sends an agent without one to every room, a Drop In's too.
    assert server.agent_name == "another"
    assert server.options["ws_url"] == "ws://127.0.0.1:7880"
    assert (server.options["api_key"], server.options["api_secret"]) == ("tests", SECRET)


def test_it_ends_a_conversation_that_leaks(
    livekit: Callable[..., list[Server]], make_settings: Any
) -> None:
    made = livekit()
    _made(make_settings(agent={"conversation_memory": 300}))
    assert made[0].options["job_memory_limit_mb"] == 300


def test_it_is_full_by_its_conversations_whatever_the_machine_does(
    livekit: Callable[..., list[Server]], make_settings: Any
) -> None:
    made = livekit()
    _made(make_settings(agent={"max_conversations": 4, "idle_processes": 3}))
    [server] = made
    assert server.options["num_idle_processes"] == 3
    loads = []
    for conversations in range(5):
        server.active_jobs = [object()] * conversations
        loads.append(server.options["load_fnc"](server))
    # LiveKit Agents takes none at its threshold, or past it.
    threshold = server.options["load_threshold"]
    assert [load < threshold for load in loads] == [True, True, True, True, False]
    # Nor does LiveKit offer it one, past its own.
    assert [load < LIVEKIT_FULL for load in loads] == [True, True, True, True, False]


def test_those_that_begin_count_as_much_as_those_that_it_holds(
    livekit: Callable[..., list[Server]], make_settings: Any
) -> None:
    """LiveKit Agents adds them to the load (worker.py, _get_effective_load, 1.9.7)."""
    made = livekit()
    for most in range(1, 101):
        _made(make_settings(agent={"max_conversations": most, "idle_processes": 1}))
        load, threshold = (made[-1].options[each] for each in ("load_fnc", "load_threshold"))
        for held in range(1, most + 1):
            made[-1].active_jobs = [object()] * held
            each = load(made[-1]) / held
            assert load(made[-1]) + (most - held) * each >= threshold
            assert held == most or load(made[-1]) + (most - held - 1) * each < threshold


@pytest.mark.anyio
async def test_it_stops_once_its_conversations_ended(
    livekit: Callable[..., list[Server]], make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    made = livekit(under_way=2)
    stop = asyncio.Event()
    serving = asyncio.create_task(serve(make_settings(), SECRETS, stop, asyncio.Event()))
    done, _ = await asyncio.wait([serving], timeout=0.05)
    [server] = made
    assert not done
    assert not server.draining.is_set()
    stop.set()
    await asyncio.wait_for(server.draining.wait(), 5)
    done, _ = await asyncio.wait([serving], timeout=0.05)
    assert not done
    assert not server.closed.is_set()
    server.over.set()
    await asyncio.wait_for(serving, 5)
    assert server.closed.is_set()
    assert _warned(caplog) == []


@pytest.mark.anyio
async def test_told_twice_it_ends_its_conversations_itself(
    livekit: Callable[..., list[Server]], make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    made = livekit(under_way=2)
    stop, at_once = asyncio.Event(), asyncio.Event()
    stop.set()
    serving = asyncio.create_task(serve(make_settings(), SECRETS, stop, at_once))
    done, _ = await asyncio.wait([serving], timeout=0.05)
    assert not done
    at_once.set()
    await asyncio.wait_for(serving, 5)
    assert made[0].closed.is_set()
    assert _warned(caplog) == [("the agent process ends the conversations under way", 2)]


@pytest.mark.anyio
async def test_past_its_drain_it_ends_its_conversations_itself(
    livekit: Callable[..., list[Server]], make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    made = livekit(under_way=1, late=TimeoutError())
    stop = asyncio.Event()
    stop.set()
    settings = make_settings(agent={"drain_timeout": 70, "stop_timeout": 16})
    await asyncio.wait_for(serve(settings, SECRETS, stop, asyncio.Event()), 5)
    [server] = made
    assert server.options["drain_timeout"] == 70
    assert server.options["shutdown_process_timeout"] == 16
    assert server.closed.is_set()
    assert _warned(caplog) == [("the agent process ends the conversations under way", 1)]


@pytest.mark.anyio
async def test_it_fails_once_livekit_cannot_be_reached(
    livekit: Callable[..., list[Server]], make_settings: Any
) -> None:
    """Its supervisor then starts it again, and sees that it does not work."""
    made = livekit(fails=RuntimeError("no LiveKit"))
    with pytest.raises(RuntimeError, match="no LiveKit"):
        await asyncio.wait_for(serve(make_settings(), SECRETS, asyncio.Event(), asyncio.Event()), 5)
    assert made[0].closed.is_set()
    assert not made[0].draining.is_set()


def test_a_signal_stops_it_and_a_second_one_at_once(
    livekit: Callable[..., list[Server]], make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    async def run(server: Server) -> None:
        signal.raise_signal(signal.SIGTERM)
        await server.closed.wait()

    async def drain(_server: Server) -> None:
        # The conversations never end by themselves.
        signal.raise_signal(signal.SIGINT)
        await asyncio.Event().wait()

    livekit(run=run, drain=drain, under_way=1)
    before = {each: signal.getsignal(each) for each in STOP_SIGNALS}
    agent.run(make_settings(), SECRETS)
    assert {each: signal.getsignal(each) for each in STOP_SIGNALS} == before
    ours = [each for each in caplog.records if each.name == agent.__name__]
    assert [(each.getMessage(), each.levelno) for each in ours] == [
        (NO_MODEL, logging.WARNING),
        ("the agent process stops", logging.INFO),
        ("the agent process ends the conversations under way", logging.WARNING),
        ("the agent process has stopped", logging.INFO),
    ]
    assert ours[1].signal == "SIGTERM"


def test_livekit_agents_loads_none_of_its_own_models(
    livekit: Callable[..., list[Server]], make_settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """They take more memory than ten conversations, and the engine does what they do."""

    async def run(_server: Server) -> None:
        signal.raise_signal(signal.SIGTERM)

    livekit(run=run)
    agent.run(make_settings(), replace(SECRETS, model_key="hunter2"))
    assert NO_MODEL not in caplog.messages
    # What each of its processes runs as it starts.
    from livekit.agents.ipc import _preload

    assert _preload._local_inference_models() is False


# LiveKit Agents' own, as it makes what it uploads the log with: an error would keep it from it.
@pytest.mark.filterwarnings("ignore:`LoggingHandler` in:DeprecationWarning")
@pytest.mark.anyio
async def test_livekit_cloud_is_sent_nothing_of_a_conversation(
    make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a project of LiveKit Cloud's that asks for each conversation's log, whether or not
    the conversation went well."""
    sent = []

    async def take(request: web.Request) -> web.Response:
        sent.append(request.path)
        return web.Response()

    held = []

    async def hold(*_: object, name: str, model_key: str, **__: object) -> None:
        logging.getLogger("ai_cloud").error("what no one else is to have")
        held.append((name, model_key))
        if name == "fails":
            raise RuntimeError("it failed")

    monkeypatch.setattr(agent.conversations, "hold", hold)
    # As a job has them, by which it signs what it uploads.
    monkeypatch.setenv("LIVEKIT_API_KEY", LIVEKIT_KEYS.api_key)
    monkeypatch.setenv("LIVEKIT_API_SECRET", LIVEKIT_KEYS.api_secret)
    application = web.Application()
    application.router.add_route("*", "/{path:.*}", take)
    async with TestServer(application) as cloud:
        monkeypatch.setenv("LIVEKIT_OBSERVABILITY_URL", str(cloud.make_url("")).rstrip("/"))
        for name in ("ends", "fails"):
            job = _job(name)
            # What LiveKit Agents does around each job (ipc/job_proc_lazy_main.py, 1.9.7).
            job._on_setup()
            job._start_log_buffering()
            with contextlib.suppress(RuntimeError):
                await agent._converse(make_settings(), replace(SECRETS, model_key="key"), job)
            await job._on_cleanup()
    assert held == [("ends", "key"), ("fails", "key")]
    assert sent == []


def _job(room: str) -> JobContext:
    """A conversation's, from a project that asks for its recording."""
    asked = livekit_agent.Job(id=room, room=models.Room(name=room), enable_recording=True)
    return JobContext(
        proc=JobProcess(
            executor_type=JobExecutorType.PROCESS, user_arguments=None, http_proxy=None
        ),
        info=RunningJobInfo(
            accept_arguments=JobAcceptArguments(name="", identity="agent", metadata=""),
            job=asked,
            url="wss://project.livekit.example",
            token="",
            worker_id="AW_1",
            fake_job=False,
        ),
        room=rtc.Room(),
        on_connect=lambda: None,
        on_shutdown=lambda _reason: None,
        inference_executor=None,
    )


def _made(settings: CloudSettings) -> None:
    async def make() -> None:
        agent_server(settings, SECRETS)

    asyncio.run(make())


def _warned(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int]]:
    """The agent's warnings, each with the conversations it names."""
    return [
        (each.getMessage(), each.conversations)
        for each in caplog.records
        if each.name == agent.__name__ and each.levelno == logging.WARNING
    ]

# SPDX-License-Identifier: MIT
"""The ``agent`` process: the agent of each conversation, on LiveKit Agents
(docs/decisions/0032-the-agent-process.md).

It registers with the deployment's LiveKit server under ``[conversation] agent_name``, which the
api dispatches to each conversation's room, and never without a name: an agent without one is
sent to every room, a Drop In's too, where no agent may be (docs/decisions/0031-conversations.md,
decision 2). LiveKit offers it each conversation, over the connection that it opened, and it
takes as many at once as ``[agent] max_conversations`` says. Each has a process of its own, one
of those that wait ready, which ends with it. Any number of agent processes may run, on as many
machines: LiveKit shares the conversations among them.

It stops on SIGINT or SIGTERM, and on Ctrl+Break on Windows. It then takes no conversation
more, and waits for its own to end, within ``drain_timeout``; past it, or once it is told a
second time, it ends them itself.
"""

import asyncio
import logging
import os
import signal
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Self

from livekit.agents import (
    AgentServer,
    AutoSubscribe,
    JobContext,
    JobExecutorType,
    JobProcess,
    RecordingOptions,
)

from ai_cloud.conversation import agent as conversations
from ai_cloud.conversation.api import NO_MODEL, model_key
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.entry.stopping import when_told_to_stop
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.database import DATABASE_URL_ENV, create_engine, database_url
from ai_cloud.shared.livekit import LiveKit, LiveKitKeys
from ai_cloud.shared.secrets import read_secret

APPLICATION_NAME = "ai-cloud agent"  # how its connections appear in PostgreSQL

# What LiveKit Agents reads the agent's name from, before the name that it is given (worker.py,
# rtc_session, 1.9.7).
NAME_OVERRIDE_ENV = "LIVEKIT_AGENT_NAME_OVERRIDE"
# Whether LiveKit Agents loads the models that it has of its own, for a voice and for the end of
# a turn, as its processes start: about 400 MiB (ipc/_preload.py, 1.9.7).
LOCAL_MODELS_ENV = "LIVEKIT_AGENTS_PRELOAD_LOCAL_INFERENCE"
# What LiveKit Agents sends to LiveKit Cloud of a conversation: nothing. A project of LiveKit
# Cloud's with "Agent observability" asks it for all of these, and one whose agent has not said
# is sent its log as it ends (job.py, _on_cleanup, 1.9.7).
_KEPT_HERE = RecordingOptions(audio=False, traces=False, logs=False, transcript=False)

# The load past which LiveKit offers a server of agents nothing more: its own ``[agents]
# target_load``, by default (pkg/agent/config.go, v1.14.1), as LiveKit Agents' own threshold is.
_FULL = 0.7

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentSecrets:
    """What the agent needs from the environment or the secret store."""

    database_url: str = field(repr=False)
    livekit: LiveKitKeys
    # None where the deployment has no model, which it may run without.
    model_key: str | None = field(repr=False, default=None)

    @classmethod
    def read(cls, settings: CloudSettings, environ: Mapping[str, str] | None = None) -> Self:
        """The secrets that ``settings`` need, checked; ``ConfigError`` names what is missing
        or malformed, an environment that would give the agent another name included."""
        livekit = LiveKitKeys.read(settings.livekit, environ)
        if livekit is None:
            raise ConfigError("the agent needs a LiveKit server: [livekit] url and api_url")
        if (os.environ if environ is None else environ).get(NAME_OVERRIDE_ENV):
            raise ConfigError(
                f"{NAME_OVERRIDE_ENV} is set: the agent's name is [conversation] agent_name"
            )
        database = read_secret(DATABASE_URL_ENV, environ)
        database_url(database)
        return cls(
            database_url=database,
            livekit=livekit,
            model_key=model_key(settings.conversation, environ),
        )


def agent_server(settings: CloudSettings, secrets: AgentSecrets) -> AgentServer:
    """The server that LiveKit offers the conversations to."""
    agent = settings.agent

    def load(server: AgentServer) -> float:
        # By count, and not by the machine's CPU, as LiveKit Agents reads it by default: what
        # else the machine runs is not the agent's to weigh.
        return _FULL * len(server.active_jobs) / agent.max_conversations

    server = AgentServer(
        ws_url=settings.livekit.agent_url,
        api_key=secrets.livekit.api_key,
        api_secret=secrets.livekit.api_secret,
        host=agent.host,
        port=agent.port,
        job_executor_type=JobExecutorType.PROCESS,
        load_fnc=load,
        # Half a conversation before it is full: LiveKit Agents adds to the load those that
        # begin, each as large as one that it holds, which rounds.
        load_threshold=_FULL * (1 - 0.5 / agent.max_conversations),
        num_idle_processes=agent.idle_processes,
        job_memory_limit_mb=agent.conversation_memory,
        # It says what it ended for its memory, which is enough.
        job_memory_warn_mb=0,
        initialize_process_timeout=agent.ready_timeout,
        shutdown_process_timeout=agent.stop_timeout,
        drain_timeout=agent.drain_timeout,
        setup_fnc=_prepare,
        # Loaded once, for every conversation's process, which on Linux shares its memory.
        preload_modules=["ai_cloud.__main__", __name__],
    )
    server.rtc_session(
        partial(_converse, settings, secrets), agent_name=settings.conversation.agent_name
    )
    return server


async def serve(
    settings: CloudSettings, secrets: AgentSecrets, stop: asyncio.Event, at_once: asyncio.Event
) -> None:
    """Hold the conversations that LiveKit offers until ``stop`` is set, then those under way
    until they end, within ``drain_timeout``, or until ``at_once`` is set too. ``RuntimeError``
    once LiveKit cannot be reached for minutes."""
    server = agent_server(settings, secrets)
    running = asyncio.create_task(server.run())
    try:
        if await _comes(stop, running):
            await _drain(server, at_once)
    finally:
        await server.aclose()
    await running


async def _drain(server: AgentServer, at_once: asyncio.Event) -> None:
    draining = asyncio.create_task(server.drain())
    if not await _comes(at_once, draining):
        try:
            await draining
            return
        except TimeoutError:
            pass
    draining.cancel()
    log.warning(
        "the agent process ends the conversations under way",
        extra={"conversations": len(server.active_jobs)},
    )


async def _comes(event: asyncio.Event, task: asyncio.Task[None]) -> bool:
    """Wait until ``event`` is set, or ``task`` done: whether ``event`` was, first."""
    waiting = asyncio.create_task(event.wait())
    await asyncio.wait([task, waiting], return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    return not task.done()


def _prepare(_process: JobProcess) -> None:
    conversations.prepare()


async def _converse(settings: CloudSettings, secrets: AgentSecrets, job: JobContext) -> None:
    """Hold one conversation, in the process that LiveKit Agents gave it."""
    # First of all: the end of a job that failed before it is one that has not said.
    job.init_recording(_KEPT_HERE)
    database = create_engine(secrets.database_url, settings.database, APPLICATION_NAME)
    rooms = LiveKit(settings.livekit, secrets.livekit)
    try:
        await conversations.hold(
            settings.conversation,
            database,
            rooms,
            job.room,
            name=job.job.room.name,
            connect=partial(job.connect, auto_subscribe=AutoSubscribe.SUBSCRIBE_NONE),
            model_key=secrets.model_key,
        )
    finally:
        await rooms.aclose()
        # The process ends with its conversation.
        job.shutdown(reason="the conversation ended")


def run(settings: CloudSettings, secrets: AgentSecrets) -> None:
    """Hold conversations until the process is told to stop."""
    # The engine hears both. Read by the processes that LiveKit Agents starts.
    os.environ[LOCAL_MODELS_ENV] = "0"
    if secrets.model_key is None:
        log.warning(NO_MODEL)
    asyncio.run(_until_stopped(settings, secrets))
    log.info("the agent process has stopped")


async def _until_stopped(settings: CloudSettings, secrets: AgentSecrets) -> None:
    stop, at_once = asyncio.Event(), asyncio.Event()

    def told(signum: signal.Signals) -> None:
        if stop.is_set():
            at_once.set()
            return
        log.info("the agent process stops", extra={"signal": signum.name})
        stop.set()

    with when_told_to_stop(told):
        await serve(settings, secrets, stop, at_once)

# SPDX-License-Identifier: MIT
"""The worker process: it relays the modules' events, and runs their consumers and their sweeps,
until it is told to stop."""

import asyncio
import signal
import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest
from events_module import EVENTS, until
from rooms import KEYS as LIVEKIT_KEYS

from ai_cloud.accounts.api import OUTBOX, HomeDeleted
from ai_cloud.entry import worker
from ai_cloud.entry.stopping import STOP_SIGNALS
from ai_cloud.entry.worker import WorkerSecrets, serve
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.events import Consumer, Event
from ai_cloud.shared.livekit import LiveKitKeys
from ai_cloud.shared.redis import create_redis
from ai_cloud.shared.sweeps import Sweep

# Connections open as they are first used: the tests that name these reach neither.
DATABASE = "postgresql://cloud:hunter2@127.0.0.1:1/cloud"
REDIS = "redis://:hunter2@127.0.0.1:1/0"
LIVEKIT = {"AI_CLOUD_LIVEKIT_API_KEY": "key", "AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"}


def test_the_secrets_are_read_and_checked(make_settings: Any) -> None:
    settings = make_settings()
    both = {"AI_CLOUD_DATABASE_URL": DATABASE, "AI_CLOUD_REDIS_URL": REDIS}
    secrets = WorkerSecrets.read(settings, both | LIVEKIT)
    assert secrets == WorkerSecrets(DATABASE, REDIS, LiveKitKeys("key", "hunter2"))
    # A configuration that names no LiveKit server reads no keys of one.
    unnamed = make_settings(livekit={"url": "", "api_url": ""})
    assert WorkerSecrets.read(unnamed, both).livekit is None
    with pytest.raises(ConfigError, match="AI_CLOUD_LIVEKIT_API_KEY") as caught:
        WorkerSecrets.read(settings, both | {"AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"})
    assert "hunter2" not in str(caught.value)
    for environ, problem in (
        ({"AI_CLOUD_REDIS_URL": REDIS}, "AI_CLOUD_DATABASE_URL"),
        ({"AI_CLOUD_DATABASE_URL": DATABASE}, "AI_CLOUD_REDIS_URL"),
        (
            {
                "AI_CLOUD_DATABASE_URL": "mysql://cloud:hunter2@db/cloud",
                "AI_CLOUD_REDIS_URL": REDIS,
            },
            "postgresql://",
        ),
        (
            {"AI_CLOUD_DATABASE_URL": DATABASE, "AI_CLOUD_REDIS_URL": "http://:hunter2@cache"},
            "AI_CLOUD_REDIS_URL must be",
        ),
    ):
        with pytest.raises(ConfigError, match=problem) as caught:
            WorkerSecrets.read(settings, environ | LIVEKIT)
        assert "hunter2" not in str(caught.value)


@pytest.mark.anyio
async def test_the_worker_relays_and_consumes_until_it_is_stopped(
    database: str, redis_url: str, make_settings: Any, tmp_path: Path
) -> None:
    settings = make_settings(events=EVENTS, worker={"heartbeat_timeout": 0.2})
    seen: list[Event] = []
    limits: list[int] = []
    beat = tmp_path / "beat"

    async def handle(event: Event) -> None:
        seen.append(event)

    async def removing(limit: int) -> int:
        limits.append(limit)
        return 0

    consumer = Consumer("tests.home_deletions", {HomeDeleted.TYPE: handle})
    stop = asyncio.Event()
    running = asyncio.create_task(
        serve(
            settings,
            WorkerSecrets(database, redis_url, LIVEKIT_KEYS),
            stop,
            consumers=lambda _settings, _engine, _redis, _livekit: [consumer],
            sweeps=lambda _settings, _engine, _redis, _livekit: [
                Sweep("tests.rows", 3600, removing)
            ],
            heartbeat=beat,
        )
    )
    home_id = uuid.uuid7()
    engine = create_engine(database, settings.database, "ai-cloud tests")
    try:
        async with engine.begin() as connection:
            await OUTBOX.write(connection, HomeDeleted(home_id))
    finally:
        await engine.dispose()

    async def handled() -> bool:
        return len(seen) == 1 and len(limits) == 1

    await until(handled)
    # Its heartbeat, from its start, renewed every half of its timeout while it works, and gone
    # once it stops.
    first = beat.stat().st_mtime_ns

    async def renewed() -> bool:
        return beat.stat().st_mtime_ns > first

    await until(renewed)
    stop.set()
    await asyncio.wait_for(running, 5)
    assert not beat.exists()
    assert HomeDeleted.from_data(seen[0].data) == HomeDeleted(home_id)
    # The sweep ran as the worker started, with the worker's batch_size.
    assert limits == [settings.sweeps.batch_size]


@pytest.mark.anyio
@pytest.mark.parametrize("where", ["given", "by default"])
async def test_a_worker_that_cannot_write_its_heartbeat_fails_at_once(
    make_settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    # In a directory that is not there: the one given, or the temporary directory by default.
    gone = tmp_path / "gone"
    heartbeat = gone / "beat" if where == "given" else None
    if heartbeat is None:
        monkeypatch.setattr(tempfile, "tempdir", str(gone))
    stop = asyncio.Event()
    secrets = WorkerSecrets(DATABASE, REDIS, LIVEKIT_KEYS)
    with pytest.raises(FileNotFoundError):
        await asyncio.wait_for(serve(make_settings(), secrets, stop, heartbeat=heartbeat), 5)


@pytest.mark.anyio
async def test_the_worker_runs_every_module_s_sweeps(make_settings: Any) -> None:
    settings = make_settings(
        accounts={"sweeps": {"idle_sessions": 1, "expired_invitations": 2, "first_answers": 3}},
        devices={"sweeps": {"expired_challenges": 4, "first_answers": 5}},
        drop_ins={"sweeps": {"abandoned": 6, "unstarted": 7, "orphans": 8, "records": 9}},
        conversation={"sweeps": {"orphans": 10, "ended": 11}},
    )
    engine = create_engine(DATABASE, settings.database, "ai-cloud tests")
    redis = create_redis(REDIS, settings.redis)
    try:
        sweeps = worker.module_sweeps(settings, engine, redis, None)
    finally:
        await redis.aclose()
        await engine.dispose()
    # Each with its own interval.
    assert [(sweep.name, sweep.interval) for sweep in sweeps] == [
        ("accounts.idle_sessions", 1),
        ("accounts.expired_invitations", 2),
        ("accounts.first_answers", 3),
        ("devices.expired_challenges", 4),
        ("devices.first_answers", 5),
        ("drop_ins.abandoned", 6),
        ("drop_ins.unstarted", 7),
        ("drop_ins.orphans", 8),
        ("drop_ins.records", 9),
        ("conversation.orphans", 10),
        ("conversation.ended", 11),
    ]


@pytest.mark.parametrize("signum", STOP_SIGNALS, ids=lambda each: signal.Signals(each).name)
def test_a_signal_stops_the_worker(
    monkeypatch: pytest.MonkeyPatch,
    make_settings: Any,
    caplog: pytest.LogCaptureFixture,
    signum: int,
) -> None:
    before = signal.getsignal(signum)

    async def told_to_stop(_settings: Any, _secrets: Any, stop: asyncio.Event) -> None:
        signal.raise_signal(signum)
        await asyncio.wait_for(stop.wait(), 5)

    monkeypatch.setattr(worker, "serve", told_to_stop)
    worker.run(make_settings(), WorkerSecrets(DATABASE, REDIS, LIVEKIT_KEYS))
    # What handled the signal before handles it again.
    assert signal.getsignal(signum) == before
    [stopping] = [r for r in caplog.records if r.getMessage() == "the worker process stops"]
    assert stopping.signal == signal.Signals(signum).name
    assert caplog.records[-1].getMessage() == "the worker process has stopped"

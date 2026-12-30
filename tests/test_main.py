# SPDX-License-Identifier: MIT
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
import redis
from sqlalchemy import text

from ai_cloud import software_version
from ai_cloud.__main__ import ENVIRONMENT_ENV, main
from ai_cloud.accounts.api import OUTBOX, HomeDeleted
from ai_cloud.conversation.api import GEMINI_API_KEY_ENV
from ai_cloud.entry import agent, api, migrate, worker
from ai_cloud.entry.agent import NAME_OVERRIDE_ENV, AgentSecrets
from ai_cloud.entry.health import CHECKS, Heartbeat, heartbeat_path
from ai_cloud.entry.settings import ApiSettings
from ai_cloud.entry.worker import WorkerSecrets
from ai_cloud.shared.catalog import LOCALES_DIR_ENV
from ai_cloud.shared.config import default_config_dir
from ai_cloud.shared.database import create_engine
from ai_cloud.shared.jose import SigningKeys
from ai_cloud.shared.livekit import LiveKitKeys

STARTUP = 20.0  # seconds a process may take to answer, on a slow CI machine
# Connections open as they are first used: the api's health check reaches neither.
DATABASE = "postgresql://cloud:hunter2@127.0.0.1:1/cloud"
REDIS = "redis://127.0.0.1:1/0"
# The keys of the LiveKit server that the development environment names.
LIVEKIT = {"AI_CLOUD_LIVEKIT_API_KEY": "key", "AI_CLOUD_LIVEKIT_API_SECRET": "hunter2"}


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    """A copy of this checkout's configuration, for a test to add a local.toml to."""
    return Path(shutil.copytree(default_config_dir(), tmp_path / "config"))


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch, jwk_set: Callable[[int], str]) -> dict[str, str]:
    """The api's secrets, in the environment."""
    values = {
        "AI_CLOUD_DATABASE_URL": DATABASE,
        "AI_CLOUD_REDIS_URL": REDIS,
        "AI_CLOUD_SIGNING_KEYS": jwk_set(1),
        **LIVEKIT,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


@pytest.fixture(autouse=True)
def served(monkeypatch: pytest.MonkeyPatch) -> list[ApiSettings]:
    """What the api would have been served with. Nothing is served in the tests' own
    process, even when a test reaches it by mistake."""
    calls: list[ApiSettings] = []
    monkeypatch.setattr(
        api, "run", lambda settings, _secrets, _catalogs: calls.append(settings.api)
    )
    return calls


@pytest.fixture(autouse=True)
def migrated(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """What ``migrate`` would have done. Nothing reaches a database."""
    calls: list[tuple[str, ...]] = []

    async def run(url: str, _settings: Any) -> None:
        calls.append(("migrate", url))

    async def revise(url: str, _settings: Any, module: Any, message: str) -> Path:
        calls.append(("revise", url, module.schema, message))
        return Path("written.py")

    monkeypatch.setattr(migrate, "migrate", run)
    monkeypatch.setattr(migrate, "revise", revise)
    return calls


@pytest.fixture(autouse=True)
def worked(monkeypatch: pytest.MonkeyPatch) -> list[WorkerSecrets]:
    """What the worker would have worked with. Nothing works in the tests' own process."""
    calls: list[WorkerSecrets] = []
    monkeypatch.setattr(worker, "run", lambda _settings, secrets: calls.append(secrets))
    return calls


@pytest.fixture(autouse=True)
def attended(monkeypatch: pytest.MonkeyPatch) -> list[AgentSecrets]:
    """What the agent would have held conversations with. None is held in the tests' own
    process."""
    calls: list[AgentSecrets] = []
    monkeypatch.setattr(agent, "run", lambda _settings, secrets: calls.append(secrets))
    return calls


def test_the_environment_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["api"])
    assert caught.value.code == 2
    assert ENVIRONMENT_ENV in capsys.readouterr().err


@pytest.mark.usefixtures("secrets")
def test_the_environment_comes_from_the_command_line_or_a_variable(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, served: list[ApiSettings]
) -> None:
    # As a deployment's local.toml has it, with its names (ai-platform's ADR-0022, decision 5).
    local = (
        "[api]\nport = 8123\n"
        '[app_api]\naddress = "https://api.cloud.example"\n'
        '[accounts.join]\naddress = "https://cloud.example"\napp_id = "com.example.app"\n'
        '[devices]\nserver = "https://device.cloud.example"\n'
    )
    (config_dir / "local.toml").write_text(local, encoding="utf-8")
    assert main(["api", "--environment", "development", "--config-dir", str(config_dir)]) == 0
    monkeypatch.setenv(ENVIRONMENT_ENV, "production")
    assert main(["api", "--config-dir", str(config_dir)]) == 0
    same = {
        "port": 8123,
        "ws_close_timeout": 2,
        "shutdown_timeout": 3,
        "health_timeout": 5,
        "max_request_target": 8192,
        "max_request_head": 16384,
        "max_request_fields": 100,
    }
    # Production's proxy is cloudflared, at an address of Docker's pools (deploy/).
    proxy = ["172.16.0.0/12", "192.168.0.0/16"]
    assert served == [
        ApiSettings(
            host="127.0.0.1", access_log=True, forwarded_allow_ips=["127.0.0.1", "::1"], **same
        ),
        ApiSettings(host="0.0.0.0", access_log=False, forwarded_allow_ips=proxy, **same),
    ]


@pytest.mark.parametrize(
    "missing", ["AI_CLOUD_DATABASE_URL", "AI_CLOUD_SIGNING_KEYS", "AI_CLOUD_LIVEKIT_API_SECRET"]
)
def test_the_api_stops_without_its_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    secrets: dict[str, str],
    served: list[ApiSettings],
    missing: str,
) -> None:
    monkeypatch.delenv(missing)
    assert main(["api", "--environment", "development"]) == 2
    error = capsys.readouterr().err
    assert missing in error
    assert "hunter2" not in error
    assert served == []


def test_the_api_stops_at_a_broken_catalog(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    secrets: dict[str, str],
    served: list[ApiSettings],
    tmp_path: Path,
) -> None:
    (tmp_path / "en.json").write_text('{"accounts.join.title": 1}', encoding="utf-8")
    monkeypatch.setenv(LOCALES_DIR_ENV, str(tmp_path))
    assert main(["api", "--environment", "development"]) == 2
    assert "en.json: not an object of messages" in capsys.readouterr().err
    assert served == []


def test_migrate_needs_the_database_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    migrated: list[tuple[str, ...]],
) -> None:
    assert main(["migrate", "--environment", "development"]) == 2
    assert "AI_CLOUD_DATABASE_URL" in capsys.readouterr().err
    monkeypatch.setenv("AI_CLOUD_DATABASE_URL", DATABASE)
    assert main(["migrate", "--environment", "development"]) == 0
    assert (
        main(
            [
                "migrate",
                "--environment",
                "development",
                "--revision",
                "Add a column",
                "--module",
                "accounts",
            ]
        )
        == 0
    )
    assert migrated == [
        ("migrate", DATABASE),
        ("revise", DATABASE, "accounts", "Add a column"),
    ]
    assert capsys.readouterr().out.strip() == "written.py"


def test_the_worker_needs_the_database_redis_and_livekit_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    worked: list[WorkerSecrets],
) -> None:
    needed = {"AI_CLOUD_DATABASE_URL": DATABASE, "AI_CLOUD_REDIS_URL": REDIS, **LIVEKIT}
    for name, value in needed.items():
        assert main(["worker", "--environment", "development"]) == 2
        error = capsys.readouterr().err
        assert name in error
        assert "hunter2" not in error
        monkeypatch.setenv(name, value)
    assert main(["worker", "--environment", "development"]) == 0
    assert worked == [WorkerSecrets(DATABASE, REDIS, LiveKitKeys("key", "hunter2"))]


def test_the_agent_needs_livekit_and_the_database_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    attended: list[AgentSecrets],
) -> None:
    for name, value in {**LIVEKIT, "AI_CLOUD_DATABASE_URL": DATABASE}.items():
        assert main(["agent", "--environment", "development"]) == 2
        error = capsys.readouterr().err
        assert name in error
        assert "hunter2" not in error
        monkeypatch.setenv(name, value)
    assert main(["agent", "--environment", "development"]) == 0
    assert attended == [AgentSecrets(DATABASE, LiveKitKeys("key", "hunter2"))]
    # A model's key, it can do without.
    monkeypatch.setenv(GEMINI_API_KEY_ENV, "hunter2")
    assert main(["agent", "--environment", "development"]) == 0
    assert attended[1:] == [AgentSecrets(DATABASE, LiveKitKeys("key", "hunter2"), "hunter2")]
    assert "hunter2" not in repr(attended)


@pytest.mark.usefixtures("secrets")
def test_the_agent_stops_where_it_could_not_serve(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config_dir: Path,
    attended: list[AgentSecrets],
) -> None:
    """Without a LiveKit server; and where another name than the api dispatches would be
    given to it, with which no conversation would reach it."""
    command = ["agent", "--environment", "development", "--config-dir", str(config_dir)]
    monkeypatch.setenv(NAME_OVERRIDE_ENV, "another")
    assert main(command) == 2
    error = capsys.readouterr().err
    assert NAME_OVERRIDE_ENV in error
    assert "another" not in error
    monkeypatch.delenv(NAME_OVERRIDE_ENV)
    (config_dir / "local.toml").write_text('[livekit]\nurl = ""\napi_url = ""\n', encoding="utf-8")
    assert main(command) == 2
    assert "the agent needs a LiveKit server" in capsys.readouterr().err
    assert attended == []


def test_only_the_agent_loads_livekit_s_native_code_and_a_model_s_sdk() -> None:
    """docs/decisions/0032-the-agent-process.md, decision 1."""
    program = (
        "import sys\n"
        "import ai_cloud.__main__\n"
        "others = ('livekit.rtc', 'livekit.agents', 'google.genai')\n"
        "print([each for each in others if each in sys.modules])\n"
    )
    command = [sys.executable, "-c", program]
    ran = subprocess.run(command, capture_output=True, text=True, timeout=60, check=True)
    assert ran.stdout.strip() == "[]"


@pytest.mark.parametrize(
    "arguments",
    [
        ["--revision", "Add a column"],
        ["--module", "accounts"],
        ["--module", "nothing", "--revision", "x"],
    ],
)
def test_a_revision_names_its_module(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["migrate", "--environment", "development", *arguments])
    assert caught.value.code == 2


def test_a_new_signing_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["signing-key"]) == 0
    printed = capsys.readouterr().out
    keys = SigningKeys.from_jwk_set(printed)
    assert keys.sign({"sub": "a"}, typ="at+jwt")
    assert len(json.loads(printed)["keys"]) == 1


@pytest.mark.parametrize(
    ("local", "problem"),
    [
        ("", "unknown environment 'staging'"),
        ("[api]\nport = 0\n", "api.port: Input should be greater than or equal to 1"),
        ("[api]\nport = 65536\n", "api.port: Input should be less than or equal to 65535"),
        ("[api]\nporrt = 1\n", "api.porrt: Extra inputs are not permitted"),
    ],
)
@pytest.mark.usefixtures("secrets")
def test_a_bad_configuration_stops_before_serving(
    capsys: pytest.CaptureFixture[str],
    config_dir: Path,
    served: list[ApiSettings],
    local: str,
    problem: str,
) -> None:
    environment = "development" if local else "staging"
    (config_dir / "local.toml").write_text(local, encoding="utf-8")
    assert main(["api", "--environment", environment, "--config-dir", str(config_dir)]) == 2
    assert problem in capsys.readouterr().err
    assert served == []


@pytest.mark.parametrize("role", ["api", "worker", "agent"])
def test_health_fails_with_1_whatever_fails_it(
    capsys: pytest.CaptureFixture[str], config_dir: Path, role: str
) -> None:
    # Docker reserves 2: a container's check exits with 0 or 1 only.
    (config_dir / "local.toml").write_text("[api]\nport = 0\n", encoding="utf-8")
    health = ["health", role, "--environment", "development", "--config-dir", str(config_dir)]
    assert main(health) == 1
    assert capsys.readouterr().err.startswith("error: api.port: ")


def test_health_checks_the_worker_by_its_heartbeat(
    capsys: pytest.CaptureFixture[str],
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    health = ["health", "worker", "--environment", "development", "--config-dir", str(config_dir)]
    assert main(health) == 1
    assert capsys.readouterr().err == "error: the worker has no heartbeat\n"
    Heartbeat(heartbeat_path(), 30).beat()
    assert main(health) == 0
    assert capsys.readouterr().out == ""


def test_health_says_what_a_process_that_works_lacks(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(CHECKS, "agent", lambda _settings: "no model")
    assert main(["health", "agent", "--environment", "development"]) == 0
    assert capsys.readouterr().out == "no model\n"


def test_health_names_the_process_it_checks(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["health", "--environment", "development"])
    assert "the following arguments are required: role" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["health", "relay", "--environment", "development"])
    # The choices as the usage line gives them, which Python's patch releases quote alike.
    error = capsys.readouterr().err
    assert "argument role: invalid choice: 'relay'" in error
    assert "{api,worker,agent}" in error


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == f"ai-cloud {software_version()}"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_the_api_process_serves_and_logs(
    capsys: pytest.CaptureFixture[str], config_dir: Path, secrets: dict[str, str]
) -> None:
    port = free_port()
    (config_dir / "local.toml").write_text(
        f'[api]\nport = {port}\n[logging]\nformat = "json"\n', encoding="utf-8"
    )
    command = [sys.executable, "-m", "ai_cloud", "api", "--environment", "development"]
    health = ["health", "api", "--environment", "development"]
    process = subprocess.Popen(
        [*command, "--config-dir", str(config_dir)],
        env={**os.environ, **secrets},
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + STARTUP
        while True:
            assert process.poll() is None, "the process stopped"
            try:
                response = httpx2.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
                break
            except httpx2.TransportError:
                assert time.monotonic() < deadline, "the process never answered"
                time.sleep(0.05)
        assert response.json() == {"status": "ok"}
        # Its container's check, which needs none of its secrets.
        assert main([*health, "--config-dir", str(config_dir)]) == 0
    finally:
        process.terminate()
        _, errors = process.communicate(timeout=STARTUP)
    assert main([*health, "--config-dir", str(config_dir)]) == 1
    assert capsys.readouterr().err.startswith("error: the api does not answer: ")
    # Every record is in the configured form, uvicorn's own included.
    entries = [json.loads(line) for line in errors.splitlines()]
    assert entries[0]["message"] == "starting the api process"
    assert entries[0]["environment"] == "development"
    assert entries[0]["version"] == software_version()
    # The test's request, then the check's.
    accesses = [entry["message"] for entry in entries if entry["logger"] == "uvicorn.access"]
    assert len(accesses) == 2
    assert all('"GET /health HTTP/1.1" 200' in access for access in accesses)
    assert not [entry for entry in entries if "color_message" in entry]


async def _write_and_forget(url: str, settings: Any, home_id: uuid.UUID | None) -> None:
    """Write an event to the accounts' outbox, or, for ``None``, empty it."""
    engine = create_engine(url, settings, "ai-cloud tests")
    try:
        async with engine.begin() as connection:
            if home_id is None:
                await connection.execute(text("TRUNCATE accounts.outbox"))
            else:
                await OUTBOX.write(connection, HomeDeleted(home_id))
    finally:
        await engine.dispose()


def test_the_worker_process_relays_until_it_is_told_to_stop(
    config_dir: Path, postgres_url: str, redis_url: str, make_settings: Any
) -> None:
    (config_dir / "local.toml").write_text('[logging]\nformat = "json"\n', encoding="utf-8")
    command = [sys.executable, "-m", "ai_cloud", "worker", "--environment", "development"]
    # Windows sends no SIGTERM, but Ctrl+Break, to a process group of the child's own.
    windows = sys.platform == "win32"
    process = subprocess.Popen(
        [*command, "--config-dir", str(config_dir)],
        env={
            **os.environ,
            "AI_CLOUD_DATABASE_URL": postgres_url,
            "AI_CLOUD_REDIS_URL": redis_url,
            **LIVEKIT,
        },
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
    )
    database = make_settings().database
    client = redis.Redis.from_url(redis_url)
    try:
        asyncio.run(_write_and_forget(postgres_url, database, uuid.uuid7()))
        deadline = time.monotonic() + STARTUP
        while not client.xlen(OUTBOX.stream):
            assert process.poll() is None, "the process stopped"
            assert time.monotonic() < deadline, "the event was never relayed"
            time.sleep(0.05)
        process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
        _, errors = process.communicate(timeout=STARTUP)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        client.close()
        asyncio.run(_write_and_forget(postgres_url, database, None))
    assert process.returncode == 0, errors
    messages = [json.loads(line)["message"] for line in errors.splitlines()]
    assert messages == [
        "starting the worker process",
        "the worker process stops",
        "the worker process has stopped",
    ]

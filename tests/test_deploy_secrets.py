# SPDX-License-Identifier: MIT
"""deploy/secrets.sh, which writes the production deployment's secrets, a file each: what it
makes and keeps, what the services read of it, and that it shows no secret. It runs from a
copy, with a ``docker`` of the test's own, which prints a signing key as the cloud's image
does."""

import json
import os
import re
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from ai_cloud.conversation.api import GEMINI_API_KEY_ENV
from ai_cloud.shared.database import DATABASE_URL_ENV, database_url
from ai_cloud.shared.jose import SIGNING_KEYS_ENV, SigningKeys, new_signing_key
from ai_cloud.shared.livekit import LIVEKIT_API_KEY_ENV, LIVEKIT_API_SECRET_ENV
from ai_cloud.shared.redis import REDIS_URL_ENV, redis_url
from ai_cloud.shared.secrets import FILE_SUFFIX, read_optional_secret, read_secret

ROOT = Path(__file__).resolve().parents[1]
PRODUCTION = yaml.safe_load(
    (ROOT / "deploy" / "compose.production.yaml").read_text(encoding="utf-8")
)
SH = shutil.which("sh")
POSIX = os.name == "posix"
# In the order the script makes them.
NAMES = [
    "postgres_password",
    "database_url",
    "redis_password",
    "redis_url",
    "redis_conf",
    "signing_keys",
    "tunnel_token",
    "livekit_api_key",
    "livekit_api_secret",
    "gemini_api_key",
]
TOKEN = "eyJhIjoiZXhhbXBsZSJ9"
LIVEKIT_KEY = "APIexample"
LIVEKIT_SECRET = "a-secret-of-the-tests-that-is-long-enough"
GEMINI_KEY = "a-key-of-the-tests"
# What the script asks for, each on a line, in its order.
GIVEN = f"{TOKEN}\n{LIVEKIT_KEY}\n{LIVEKIT_SECRET}\n{GEMINI_KEY}\n"
# Those it makes before it asks Docker for the signing keys.
BEFORE_THE_KEYS = NAMES[: NAMES.index("signing_keys")]
# Those made from each password.
DERIVED = {
    "postgres_password": ["database_url"],
    "redis_password": ["redis_url", "redis_conf"],
}

pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")

type Run = Callable[..., subprocess.CompletedProcess[str]]


class Deployment:
    def __init__(self, root: Path) -> None:
        self.dir = root / "deploy"
        self.secrets = self.dir / "secrets"
        self.calls = root / "docker-calls"
        self.keys = json.dumps({"keys": [new_signing_key()]})
        self.env: dict[str, str] = {}

    def read(self, name: str) -> str:
        return (self.secrets / name).read_text(encoding="utf-8")

    def remove(self, name: str) -> None:
        # Writable first, as Windows removes no read-only file.
        (self.secrets / name).chmod(0o600)
        (self.secrets / name).unlink()

    def contents(self) -> dict[str, str]:
        return {path.name: self.read(path.name) for path in sorted(self.secrets.iterdir())}

    def docker_calls(self) -> list[str]:
        if not self.calls.exists():
            return []
        return self.calls.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def deployment(tmp_path: Path) -> Deployment:
    deployment = Deployment(tmp_path)
    deployment.dir.mkdir()
    shutil.copy(ROOT / "deploy" / "secrets.sh", deployment.dir / "secrets.sh")
    (tmp_path / "keys.json").write_bytes(f"{deployment.keys}\n".encode())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_bytes(
        b"#!/bin/sh\n"
        b'printf \'%s\\n\' "$*" >>"$DOCKER_CALLS"\n'
        b'if [ -n "$DOCKER_FAILS" ]; then exit 125; fi\n'
        b'if [ -n "$DOCKER_SEES" ]; then\n'
        b'    stat -c "%a %n" "$DOCKER_SEES"/.*.part >"$DOCKER_SAW"\n'
        b"fi\n"
        b'cat "$DOCKER_KEYS"\n'
    )
    docker.chmod(0o755)
    deployment.env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "DOCKER_CALLS": str(deployment.calls),
        "DOCKER_KEYS": str(tmp_path / "keys.json"),
        "DOCKER_FAILS": "",
        "DOCKER_SEES": "",
        "DOCKER_SAW": str(tmp_path / "docker-saw"),
    }
    return deployment


@pytest.fixture
def run(deployment: Deployment) -> Run:
    def run_it(stdin: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        assert SH is not None
        return subprocess.run(
            [SH, str(deployment.dir / "secrets.sh")],
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**deployment.env, **env},
            timeout=60,
        )

    return run_it


def _shows_no_secret(result: subprocess.CompletedProcess[str], secrets: dict[str, str]) -> None:
    shown = result.stdout + result.stderr
    for name, value in secrets.items():
        assert value.strip() not in shown, name


def test_it_makes_every_secret_that_the_deployment_mounts(deployment: Deployment, run: Run) -> None:
    result = run(GIVEN)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"made {name}" for name in NAMES]
    assert result.stderr == ""
    secrets = deployment.contents()
    # Each, and nothing half written beside them.
    assert list(secrets) == sorted(PRODUCTION["secrets"]) == sorted(NAMES)
    _shows_no_secret(result, secrets)
    assert deployment.docker_calls() == [
        "run --rm --pull never --network none ai-cloud signing-key"
    ]


def test_the_urls_name_their_passwords_and_the_stores_services(
    deployment: Deployment, run: Run
) -> None:
    assert run(f"{TOKEN}\n").returncode == 0
    postgres, redis = deployment.read("postgres_password"), deployment.read("redis_password")
    for password in (postgres, redis):
        assert re.fullmatch(r"[0-9a-f]{64}\n", password)
    assert postgres != redis
    environment = PRODUCTION["services"]["postgres"]["environment"]
    user, database = environment["POSTGRES_USER"], environment["POSTGRES_DB"]
    assert {"postgres", "redis"} <= PRODUCTION["services"].keys()
    assert deployment.read("database_url") == (
        f"postgresql://{user}:{postgres.strip()}@postgres:5432/{database}\n"
    )
    assert deployment.read("redis_url") == f"redis://:{redis.strip()}@redis:6379/0\n"
    # What redis-server reads as its configuration (deploy/compose.production.yaml).
    assert deployment.read("redis_conf") == f"requirepass {redis.strip()}\n"


def test_the_cloud_reads_each_of_its_secrets(deployment: Deployment, run: Run) -> None:
    assert run(GIVEN).returncode == 0
    files = {
        name + FILE_SUFFIX: str(deployment.secrets / secret)
        for name, secret in (
            (DATABASE_URL_ENV, "database_url"),
            (REDIS_URL_ENV, "redis_url"),
            (SIGNING_KEYS_ENV, "signing_keys"),
            (LIVEKIT_API_KEY_ENV, "livekit_api_key"),
            (LIVEKIT_API_SECRET_ENV, "livekit_api_secret"),
            (GEMINI_API_KEY_ENV, "gemini_api_key"),
        )
    }
    database_url(read_secret(DATABASE_URL_ENV, files))
    redis_url(read_secret(REDIS_URL_ENV, files))
    assert read_secret(SIGNING_KEYS_ENV, files) == deployment.keys
    SigningKeys.from_jwk_set(read_secret(SIGNING_KEYS_ENV, files))
    assert read_secret(LIVEKIT_API_KEY_ENV, files) == LIVEKIT_KEY
    assert read_secret(LIVEKIT_API_SECRET_ENV, files) == LIVEKIT_SECRET
    assert read_secret(GEMINI_API_KEY_ENV, files) == GEMINI_KEY
    assert deployment.read("tunnel_token") == f"{TOKEN}\n"


@pytest.mark.skipif(not POSIX, reason="Windows keeps no POSIX modes")
def test_only_their_owner_reaches_them(deployment: Deployment, run: Run) -> None:
    # A directory there already, which any user may enter.
    deployment.secrets.mkdir(mode=0o755)
    deployment.secrets.chmod(0o755)
    result = run(f"{TOKEN}\n", DOCKER_SEES=str(deployment.secrets))
    assert result.returncode == 0, result.stderr
    # A file being written is its owner's alone, as the docker command sees it.
    saw = Path(deployment.env["DOCKER_SAW"]).read_text(encoding="utf-8")
    assert saw == f"600 {deployment.secrets}/.signing_keys.part\n"
    # Readable by each service's user through Docker, which mounts a file as it is; a
    # directory that no other user of the machine may enter.
    assert stat.S_IMODE(deployment.secrets.stat().st_mode) == 0o700
    for name in NAMES:
        assert stat.S_IMODE((deployment.secrets / name).stat().st_mode) == 0o444, name


def test_a_second_run_keeps_every_secret(deployment: Deployment, run: Run) -> None:
    assert run(GIVEN).returncode == 0
    before = deployment.contents()
    again = run("another-token\n" * 4)
    assert again.returncode == 0, again.stderr
    assert again.stdout.splitlines() == [f"kept {name}" for name in NAMES]
    assert deployment.contents() == before
    assert len(deployment.docker_calls()) == 1


@pytest.mark.parametrize("password", list(DERIVED))
def test_a_new_password_makes_what_holds_it_anew(
    deployment: Deployment, run: Run, password: str
) -> None:
    assert run(f"{TOKEN}\n").returncode == 0
    before = deployment.contents()
    deployment.remove(password)
    result = run()
    assert result.returncode == 0, result.stderr
    made = [
        line.removeprefix("made ")
        for line in result.stdout.splitlines()
        if line.startswith("made ")
    ]
    assert made == [password, *DERIVED[password]]
    after = deployment.contents()
    assert after[password] != before[password]
    for derived in DERIVED[password]:
        assert after[password].strip() in after[derived]
    assert {name: after[name] for name in NAMES if name not in made} == {
        name: before[name] for name in NAMES if name not in made
    }


# As after an upgrade that adds one, such as redis_conf (deploy/README.md, Upgrading).
@pytest.mark.parametrize("derived", [each for names in DERIVED.values() for each in names])
def test_a_missing_secret_is_made_from_the_password_kept(
    deployment: Deployment, run: Run, derived: str
) -> None:
    assert run(f"{TOKEN}\n").returncode == 0
    before = deployment.contents()
    deployment.remove(derived)
    result = run()
    assert result.returncode == 0, result.stderr
    assert [line for line in result.stdout.splitlines() if line.startswith("made ")] == [
        f"made {derived}"
    ]
    assert deployment.contents() == before


def test_without_a_token_the_tunnel_s_is_left_out(deployment: Deployment, run: Run) -> None:
    result = run("")
    assert result.returncode == 0, result.stderr
    [skipped] = [line for line in result.stdout.splitlines() if "tunnel_token" in line]
    assert skipped.startswith("skipped tunnel_token: ")
    assert not (deployment.secrets / "tunnel_token").exists()
    # Given on a later run.
    assert "made tunnel_token" in run(f"{TOKEN}").stdout.splitlines()
    assert deployment.read("tunnel_token") == f"{TOKEN}\n"


def test_without_livekit_s_keys_and_gemini_s_the_services_mount_empty_ones(
    deployment: Deployment, run: Run
) -> None:
    """The api and the worker mount LiveKit's whether or not deploy/local.toml names a server,
    as the agent does Gemini's without a model, and Docker makes no container that mounts a file
    that is not there."""
    names = ["livekit_api_key", "livekit_api_secret", "gemini_api_key"]
    result = run(f"{TOKEN}\n")
    assert result.returncode == 0, result.stderr
    assert [line.split(":")[0] for line in result.stdout.splitlines()[-3:]] == [
        f"skipped {name}" for name in names
    ]
    assert [deployment.read(name) for name in names] == ["", "", ""]
    # As the agent reads it.
    empty = {GEMINI_API_KEY_ENV + FILE_SUFFIX: str(deployment.secrets / "gemini_api_key")}
    assert read_optional_secret(GEMINI_API_KEY_ENV, empty) is None
    assert not [name for name in deployment.contents() if name.startswith(".")]
    # Each is asked for until it is given: here the secret, a run after the key.
    assert run(f"{LIVEKIT_KEY}\n").returncode == 0
    given = run(f" {LIVEKIT_SECRET} \r\n{GEMINI_KEY}\n")
    assert given.stdout.splitlines()[-3:] == [
        "kept livekit_api_key",
        "made livekit_api_secret",
        "made gemini_api_key",
    ]
    assert deployment.read("livekit_api_key") == f"{LIVEKIT_KEY}\n"
    assert deployment.read("livekit_api_secret") == f"{LIVEKIT_SECRET}\n"
    if POSIX:
        for name in names:
            assert stat.S_IMODE((deployment.secrets / name).stat().st_mode) == 0o444, name


def test_the_token_is_kept_without_its_blanks(deployment: Deployment, run: Run) -> None:
    assert run(f"  {TOKEN} \r\n").returncode == 0
    assert deployment.read("tunnel_token") == f"{TOKEN}\n"


def test_without_the_image_it_fails_and_leaves_nothing_half_written(
    deployment: Deployment, run: Run
) -> None:
    result = run(f"{TOKEN}\n", DOCKER_FAILS="1")
    assert result.returncode != 0
    assert "error: signing_keys needs the cloud's image: build it first" in result.stderr
    assert list(deployment.contents()) == sorted(BEFORE_THE_KEYS)
    # Once built.
    assert run(f"{TOKEN}\n").returncode == 0
    assert deployment.read("signing_keys") == f"{deployment.keys}\n"


def test_a_secret_that_comes_out_empty_is_not_kept(
    deployment: Deployment, run: Run, tmp_path: Path
) -> None:
    (tmp_path / "keys.json").write_bytes(b"\n")
    result = run(f"{TOKEN}\n")
    assert result.returncode != 0
    assert result.stderr == "error: signing_keys came out empty\n"
    assert list(deployment.contents()) == sorted(BEFORE_THE_KEYS)


def test_a_password_that_cannot_be_drawn_is_not_kept(
    deployment: Deployment, run: Run, tmp_path: Path
) -> None:
    # An od that fails in the pipe, which the shell's -e does not see.
    od = tmp_path / "bin" / "od"
    od.write_bytes(b"#!/bin/sh\nexit 1\n")
    od.chmod(0o755)
    result = run(f"{TOKEN}\n")
    assert result.returncode != 0
    assert result.stderr == "error: postgres_password could not be drawn from /dev/urandom\n"
    assert list(deployment.contents()) == []


@pytest.mark.skipif(not POSIX, reason="a terminal of POSIX's")
def test_a_token_typed_at_a_terminal_is_not_shown(deployment: Deployment) -> None:
    termios = pytest.importorskip("termios")
    assert SH is not None
    controller, terminal = os.openpty()
    try:
        process = subprocess.Popen(
            [SH, str(deployment.dir / "secrets.sh")],
            stdin=terminal,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=deployment.env,
        )
        os.close(terminal)
        terminal = -1
        # Typed once the script has turned the terminal's echo off.
        deadline = time.monotonic() + 30
        while termios.tcgetattr(controller)[3] & termios.ECHO:
            assert process.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
        os.write(controller, GIVEN.encode())
        out, err = process.communicate(timeout=60)
        assert process.returncode == 0, err
        # Its echo on again.
        assert termios.tcgetattr(controller)[3] & termios.ECHO
        os.set_blocking(controller, False)
        try:
            echoed = os.read(controller, 65536)
        except OSError:
            echoed = b""
    finally:
        if terminal >= 0:
            os.close(terminal)
        os.close(controller)
    for given in (TOKEN, LIVEKIT_KEY, LIVEKIT_SECRET, GEMINI_KEY):
        assert given.encode() not in echoed + out + err
    asked = err.decode()
    assert asked.index("The tunnel's token") < asked.index("LiveKit's API key")
    assert asked.index("LiveKit's API key") < asked.index("LiveKit's API secret")
    assert asked.index("LiveKit's API secret") < asked.index("The Gemini API's key")
    assert deployment.read("tunnel_token") == f"{TOKEN}\n"
    assert deployment.read("livekit_api_secret") == f"{LIVEKIT_SECRET}\n"


@pytest.mark.skipif(not POSIX, reason="a terminal of POSIX's")
def test_at_a_terminal_a_new_password_replaces_its_url_unasked(
    deployment: Deployment, run: Run
) -> None:
    assert run(GIVEN).returncode == 0
    deployment.remove("redis_password")
    controller, terminal = os.openpty()
    try:
        process = subprocess.Popen(
            [SH or "sh", str(deployment.dir / "secrets.sh")],
            stdin=terminal,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=deployment.env,
        )
        try:
            out, err = process.communicate(timeout=30)
        finally:
            process.kill()
    finally:
        os.close(terminal)
        os.close(controller)
    assert (process.returncode, err) == (0, b"")
    assert out.decode().splitlines() == [
        "kept postgres_password",
        "kept database_url",
        "made redis_password",
        "made redis_url",
        "made redis_conf",
        "kept signing_keys",
        "kept tunnel_token",
        "kept livekit_api_key",
        "kept livekit_api_secret",
        "kept gemini_api_key",
    ]

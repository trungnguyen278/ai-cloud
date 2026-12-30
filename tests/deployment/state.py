# SPDX-License-Identifier: MIT
"""Whether the production deployment runs as it should, a while after it started: each
service running and healthy, migrate exited with 0, none restarted, each on a read-only file
system, no log that names one it could not write to, and no record of the cloud's at
WARNING or worse, such as a worker's that cannot reach its stores while its heartbeat goes
on; but for the agent's, which says that this deployment has no model.

CI's Deployment job runs it from deploy/, with the runner's Python: it uses the standard
library only, and Docker's command line."""

import json
import logging
import subprocess
import sys

COMPOSE = ["docker", "compose", "-f", "compose.production.yaml"]
# What the kernel says to a write on a read-only mount (EROFS).
READ_ONLY = "read-only file system"
# The cloud's own services, each of whose records is a JSON object on a line in production
# (src/ai_cloud/shared/logs.py).
CLOUD = ("migrate", "api", "worker", "agent")
# What the agent says of itself, in its log and its check: CI's deployment has no key
# (src/ai_cloud/conversation/settings.py).
NO_MODEL = "no model is configured (AI_CLOUD_GEMINI_API_KEY): the agent says back what it hears"


def _run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def warnings(service: str, log: str) -> list[str]:
    """The records of ``service``'s log at WARNING or worse, each as a problem."""
    found = []
    for line in log.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue  # not a record of the cloud's, such as Docker's own
        if not isinstance(record, dict):
            continue
        level = str(record.get("level"))
        if logging.getLevelNamesMapping().get(level, logging.NOTSET) >= logging.WARNING:
            found.append(f"{service} logged {level}: {record.get('message')}")
    return found


def _logs(*services: str) -> str:
    """What the services wrote to their stdout and their stderr."""
    return subprocess.run(
        [*COMPOSE, "logs", "--no-color", "--no-log-prefix", *services],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ).stdout


def main() -> int:
    problems: list[str] = []
    expected = set(_run(*COMPOSE, "config", "--services").split())
    ids = _run(*COMPOSE, "ps", "--all", "--quiet").split()
    seen: set[str] = set()
    for container in json.loads(_run("docker", "inspect", *ids)) if ids else []:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        seen.add(service)
        state = container["State"]
        health = state.get("Health", {}).get("Status", "no check")
        restarts = container["RestartCount"]
        read_only = container["HostConfig"]["ReadonlyRootfs"]
        print(
            f"{service}: {state['Status']}, exit {state['ExitCode']}, {health}, "
            f"{restarts} restarts, read-only: {read_only}"
        )
        if service == "migrate":
            if (state["Status"], state["ExitCode"]) != ("exited", 0):
                problems.append(f"{service} did not exit with 0")
        elif (state["Status"], health) != ("running", "healthy"):
            problems.append(f"{service} is not running and healthy")
        if service == "agent" and NO_MODEL not in state["Health"]["Log"][-1]["Output"]:
            problems.append("the agent's check does not say that it has no model")
        if restarts:
            problems.append(f"{service} restarted")
        if not read_only:
            problems.append(f"{service} can write to its file system")
    if seen != expected:
        problems.append(f"the services that ran are not the deployment's: {sorted(seen)}")
    if READ_ONLY in _logs().lower():
        problems.append(f"a log says '{READ_ONLY}'")
    for service in CLOUD:
        problems.extend(warnings(service, _logs(service)))
    if (said := f"agent logged WARNING: {NO_MODEL}") in problems:
        problems.remove(said)
    else:
        problems.append("the agent's log does not say, once, that it has no model")
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

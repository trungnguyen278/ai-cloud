# SPDX-License-Identifier: MIT
"""ai-platform's test vectors (``platform/vectors/``, its README says how to run them): texts
that every side's JSON reader takes or refuses alike, messages that every side's schema
checks find valid or invalid alike, versions that every side orders alike, and values that every
side shows alike, each within the file's ``seconds``."""

import json
import time
from collections import defaultdict
from itertools import pairwise
from typing import Any

import pytest

from ai_cloud.shared.catalog import Catalog
from ai_cloud.shared.names import shown
from ai_cloud.shared.protocols import Unreadable, platform_dir, protocol_schema, read_json
from ai_cloud.updates.domain.lowests import Lowests
from ai_cloud.updates.domain.versions import Version, read_version


def _file(name: str) -> dict[str, Any]:
    path = platform_dir().parent / "vectors" / f"{name}.json"
    content = json.loads(path.read_text(encoding="utf-8"))
    assert content["vectors"], path
    return content


READING = _file("reading")
VALIDATING = _file("validating")
VERSIONS = _file("versions")
SHOWING = _file("showing")


def _bytes(vector: dict[str, Any]) -> bytes:
    """A vector's text: its ``hex``, or its ``text`` or ``parts`` in UTF-8."""
    if "hex" in vector:
        return bytes.fromhex(vector["hex"])
    if "text" in vector:
        return vector["text"].encode()
    return "".join(
        part["text"] * part.get("times", 1)
        if "text" in part
        else "".join(f"{part['before']}{n}{part['after']}" for n in range(part["times"]))
        for part in vector["parts"]
    ).encode()


def _answer(vector: dict[str, Any]) -> tuple[str, Any]:
    """How ``read_json`` answers a vector, as a WebSocket text frame or an HTTP body brings it,
    and what it read; within the file's time."""
    data = _bytes(vector)
    started = time.perf_counter()
    answer, value = "read", None
    try:
        value = read_json(data)
    except Unreadable:
        answer = "refused"
    assert time.perf_counter() - started <= READING["seconds"], vector["id"]
    return answer, value


def _ids(content: dict[str, Any]) -> list[Any]:
    return [pytest.param(vector, id=vector["id"]) for vector in content["vectors"]]


@pytest.mark.parametrize("vector", _ids(READING))
def test_each_text_is_read_as_every_side_reads_it(vector: dict[str, Any]) -> None:
    """``read`` and ``refused`` are ADR-0014's answers; ``either``, a receiver's choice. A
    vector's ``depth`` is past 64, which is as deep as the cloud reads (``MAX_DEPTH``), so it
    keeps its result here."""
    answer, value = _answer(vector)
    if vector["result"] == "either":
        return
    assert answer == vector["result"]
    if answer == "read":
        # What the platform's standard parser returns, number types included.
        expected = json.loads(_bytes(vector).decode())
        assert json.dumps(value) == json.dumps(expected)


def test_each_group_of_texts_is_answered_alike() -> None:
    """A receiver may refuse a number past a double, for one, but in every spelling or none."""
    groups: dict[str, set[str]] = defaultdict(set)
    for vector in READING["vectors"]:
        if "group" in vector:
            groups[vector["group"]].add(_answer(vector)[0])
    assert groups
    for group, answers in groups.items():
        assert len(answers) == 1, group


@pytest.mark.parametrize("vector", _ids(VALIDATING))
def test_each_message_is_checked_as_every_side_checks_it(vector: dict[str, Any]) -> None:
    schema = protocol_schema(vector["protocol"], vector["definition"])
    data = _bytes(vector)
    started = time.perf_counter()
    problem = schema.problem(read_json(data))
    assert time.perf_counter() - started <= VALIDATING["seconds"]
    assert (problem is None) == (vector["result"] == "valid"), problem
    if "keyword" in vector:
        # The cloud's answer names the rule that a message breaks (Schema.problem), so it
        # names the only one that the vector breaks (its README, Running them).
        assert problem is not None
        assert vector["keyword"] in problem, problem


@pytest.mark.parametrize("vector", _ids(SHOWING))
def test_each_value_is_shown_as_every_side_shows_it(vector: dict[str, Any]) -> None:
    """Alone, and as a value of a message, isolated or not; one that shows nothing as a missing
    value, which a message shows as its id."""
    catalog = Catalog({"en": {"a.value": "{$value}"}}, [])
    value, shows = vector["text"], vector["shows"]
    started = time.perf_counter()
    alone = shown(value)
    plain = catalog.plain_text("a.value", value=value)
    isolated = catalog.text("a.value", value=value)
    assert time.perf_counter() - started <= SHOWING["seconds"]
    assert alone == shows
    if shows is None:
        assert plain == isolated == catalog.text("a.value") == "a.value"
    else:
        assert plain == shows
        # First strong isolate, then pop directional isolate (UAX #9, 2.7), around it alone.
        assert isolated == chr(0x2068) + shows + chr(0x2069)


@pytest.mark.parametrize("vector", _ids(VERSIONS))
def test_each_group_of_versions_is_ordered_as_every_side_orders_it(
    vector: dict[str, Any],
) -> None:
    """As the cloud orders a device's software against its lowests (the cloud link 3.8,
    Update required)."""
    started = time.perf_counter()
    read = [read_version(version) for version in vector["versions"]]
    match vector["result"]:
        case "ascending":
            assert len(read) > 1
            for lower, higher in pairwise(read):
                assert lower is not None and higher is not None
                assert lower < higher and not higher < lower
        case "equal":
            assert len(read) > 1
            for one, other in pairwise(read):
                assert one is not None and other is not None
                assert not one < other and not other < one
        case "unreadable":
            [version] = vector["versions"]
            assert read == [None]
            # Below every lowest, the lowest of all included.
            lowest = Lowests(link={}, software={("robot", "m"): Version(0, 0, 0, (0,))})
            assert not lowest.allows_software("robot", "m", version)
        case result:
            raise AssertionError(result)
    assert time.perf_counter() - started <= VERSIONS["seconds"]


@pytest.mark.parametrize("protocol", VERSIONS["protocols"])
def test_a_protocol_s_semver_takes_the_versions_that_semver_reads(protocol: str) -> None:
    semver = protocol_schema(protocol, "semver")
    for vector in VERSIONS["vectors"]:
        for version in vector["versions"]:
            reads = read_version(version) is not None
            assert (semver.problem(version) is None) == reads, (vector["id"], version)


def test_the_versions_name_every_protocol_that_orders_them() -> None:
    ordering = {
        schema.parent.name
        for schema in platform_dir().glob("*/schema.json")
        if "semver" in json.loads(schema.read_text(encoding="utf-8")).get("$defs", {})
    }
    assert ordering == set(VERSIONS["protocols"])

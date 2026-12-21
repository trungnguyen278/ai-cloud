# SPDX-License-Identifier: MIT
"""The cloud's own catalogs, ``locales/``, checked as ai-platform's catalogs/README.md asks of
every component (its checks 1 to 3), and the checks themselves, on catalogs that break them."""

import dataclasses
import json
import re
import warnings
from collections.abc import Iterator, Mapping
from typing import Any

import pytest
from messageformat2 import Message
from messageformat2.datamodel import LocalDeclaration, VariableRef
from messageformat2.errors import MessageFormatError

from ai_cloud.shared.catalog import SOURCE, read_catalogs
from ai_cloud.shared.protocols import Schema, platform_dir

SCHEMA = Schema(
    "a catalog",
    json.loads((platform_dir().parent / "catalogs" / "schema.json").read_text(encoding="utf-8")),
)


# The MF2 option ``timeZone``, its name then ``=``, with what MF2 allows between them: spaces, and
# the marks and isolates of direction (UTS #35, MessageFormat, Whitespace, CLDR 49). As
# ai-platform's tools/check.py has it: not ``timeZoneStyle``, which names the value's zone.
TIME_ZONE_OPTION = re.compile(r"\btimeZone[\s\u061c\u200e\u200f\u2066-\u2069]*=")


def _nodes(node: Any) -> Iterator[Any]:
    """``node`` and all that it holds, in the library's data model."""
    yield node
    if dataclasses.is_dataclass(node):
        held = [getattr(node, field.name) for field in dataclasses.fields(node)]
    else:
        held = node if isinstance(node, list) else []
    for child in held:
        yield from _nodes(child)


def variables(message: str) -> set[str]:
    """The variables that a message is given: those that it uses or declares, but not its own."""
    nodes = list(_nodes(Message(message).datamodel))
    named = {node.name for node in nodes if isinstance(node, VariableRef)}
    return named - {node.name for node in nodes if isinstance(node, LocalDeclaration)}


def problems(catalogs: Mapping[str, Mapping[str, str]]) -> list[str]:
    """What the catalogs' rules refuse, by file and message."""
    found = []
    given: dict[str, dict[str, set[str]]] = {}
    for tag, messages in catalogs.items():
        if problem := SCHEMA.problem(messages):
            found.append(f"{tag}.json: {problem}")
        given[tag] = {}
        for message_id, message in messages.items():
            try:
                given[tag][message_id] = variables(message)
            except MessageFormatError as error:
                found.append(f"{tag}.json, {message_id}: {error}")
            if TIME_ZONE_OPTION.search(message):
                found.append(f"{tag}.json, {message_id}: sets timeZone, which the code gives")
    for tag, messages in given.items():
        for message_id, names in messages.items():
            if message_id not in catalogs[SOURCE]:
                found.append(f"{tag}.json, {message_id}: not in {SOURCE}.json")
            elif extra := names - given[SOURCE].get(message_id, names):
                found.append(f"{tag}.json, {message_id}: {sorted(extra)} not in {SOURCE}.json")
    return found


def untranslated(catalogs: Mapping[str, Mapping[str, str]]) -> dict[str, list[str]]:
    """The messages that each translation lacks, where it lacks any."""
    missing = {
        tag: sorted(catalogs[SOURCE].keys() - messages) for tag, messages in catalogs.items()
    }
    return {tag: ids for tag, ids in missing.items() if ids}


def test_the_catalogs_follow_their_rules() -> None:
    assert problems(read_catalogs()) == []


@pytest.mark.filterwarnings("default")  # a warning, not an error: the text shows in English
def test_the_catalogs_are_translated() -> None:
    for tag, missing in untranslated(read_catalogs()).items():
        warnings.warn(f"{tag}.json lacks {', '.join(missing)}", stacklevel=1)


ENGLISH = {"home.title": "{$name}'s home", "home.hello": ".input {$relation :string}\n{{Hello!}}"}


@pytest.mark.parametrize(
    ("catalogs", "says"),
    [
        ({"en": {"title": "Home"}}, "en.json: "),  # an ID has two parts
        ({"en": {"home.title": ""}}, "en.json: "),
        ({"en": {"home.title": "{{Home"}}, "en.json, home.title: "),
        ({"en": {"home.title": ".match $x\n* {{Home}}"}}, "en.json, home.title: "),
        (
            {"en": {"home.title": "{{Home"}, "vi": {"home.title": "{$name}"}},
            "en.json, home.title: ",
        ),
        ({"en": ENGLISH, "vi": {"home.name": "x"}}, "vi.json, home.name: not in en.json"),
        ({"en": ENGLISH, "vi": {"home.title": "Nhà của {$nmae}"}}, "['nmae'] not in en.json"),
        ({"en": ENGLISH, "vi": {"home.title": "{$name :number style=$by}"}}, "['by'] not in"),
        ({"en": ENGLISH, "vi": {"home.hello": ".input {$age :number}\n{{x}}"}}, "['age'] not in"),
        ({"en": {"home.at": "{$at :time timeZone=UTC}"}}, "en.json, home.at: sets timeZone"),
        (
            {"en": {"home.at": "{$at :time}"}, "vi": {"home.at": "{$at :time timeZone = |UTC|}"}},
            "vi.json, home.at: sets timeZone",
        ),
        *(
            ({"en": {"home.at": f"{{$at :time timeZone {chr(mark)} =|UTC|}}"}}, "sets timeZone")
            for mark in (0x061C, 0x200E, 0x200F, *range(0x2066, 0x206A))
        ),
    ],
)
def test_the_checks_refuse(catalogs: dict[str, dict[str, str]], says: str) -> None:
    [problem] = problems(catalogs)
    assert says in problem


@pytest.mark.parametrize(
    "message",
    [
        "At {$at :time timeZoneStyle=long}",  # the zone of the value, which the code gave
        "At {$at :time timeZoneStyle = short}",
        "Set timeZone in the code.",
    ],
)
def test_the_checks_accept_a_message_that_sets_no_zone(message: str) -> None:
    assert problems({"en": {"home.at": message}}) == []


def test_the_checks_accept_a_translation_that_lacks_a_message() -> None:
    vietnamese = {"home.hello": ".input {$relation :string}\n.match $relation\n* {{Chào!}}"}
    assert problems({"en": ENGLISH, "vi": vietnamese}) == []
    assert untranslated({"en": ENGLISH, "vi": vietnamese}) == {"vi": ["home.title"]}
    assert untranslated({"en": ENGLISH, "vi": ENGLISH}) == {}


@pytest.mark.parametrize(
    ("message", "names"),
    [
        ("Hello", set()),
        (".input {$relation :string}\n{{Hello!}}", {"relation"}),
        (".local $n = {$count :number}\n{{{$n} and {$name}}}", {"count", "name"}),
        (
            ".input {$count :number}\n.match $count\none {{{$a}}}\n* {{{#b c=$d}}}",
            {"count", "a", "d"},
        ),
    ],
)
def test_the_variables_that_a_message_is_given(message: str, names: set[str]) -> None:
    assert variables(message) == names

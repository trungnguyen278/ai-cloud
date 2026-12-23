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


# The marks and isolates of direction, which MF2 allows between its tokens and around a name
# (UTS #35, MessageFormat, Whitespace, and its grammar's ``bidi``, CLDR 49).
MF2_BIDI = "\u061c\u200e\u200f\u2066\u2067\u2068\u2069"
# The MF2 option ``timeZone``, its name then ``=``, with what MF2 allows between them: spaces, and
# the marks. As ai-platform's tools/check.py has it: not ``timeZoneStyle``, which names the
# value's zone.
TIME_ZONE_OPTION = re.compile(rf"\btimeZone[\s{MF2_BIDI}]*=")
# MF2's function ``:datetime``, which joins a date and a time by a pattern that each side's library
# chooses apart (ai-platform's catalogs/README.md, Messages): its colon after the ``{``, a space
# or a mark, then its name, which a mark may open, then the name's end. As tools/check.py has it:
# not a namespace's function, ``:x:datetime``, nor the namespace ``datetime``, nor a longer one.
DATETIME_FUNCTION = re.compile(rf"(?<=[{{\s{MF2_BIDI}]):[{MF2_BIDI}]?datetime(?=[}}\s{MF2_BIDI}])")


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
            if DATETIME_FUNCTION.search(message):
                found.append(f"{tag}.json, {message_id}: uses :datetime, not :date and :time")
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


# MF2's marks, written apart from MF2_BIDI, so that a mark that it leaves out fails a case.
MARKS = [chr(mark) for mark in (0x061C, 0x200E, 0x200F, *range(0x2066, 0x206A))]
# MF2's spaces (its grammar's ``ws``, CLDR 49), the space aside.
SPACES = ["\n", "\u3000", "\t", "\r"]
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
            ({"en": {"home.at": f"{{$at :time timeZone {mark} =|UTC|}}"}}, "sets timeZone")
            for mark in MARKS
        ),
        *(
            ({"en": {"home.at": f"{{$at :time timeZone{space}=|UTC|}}"}}, "sets timeZone")
            for space in SPACES
        ),
        ({"en": {"home.at": "Expires {$at :datetime}"}}, "en.json, home.at: uses :datetime"),
        (
            {
                "en": {"home.at": "{$at :time}"},
                "vi": {"home.at": "Hết hạn {$at :datetime dateLength=long timePrecision=minute}"},
            },
            "vi.json, home.at: uses :datetime",
        ),
        ({"en": {"home.at": "{:datetime}"}}, "uses :datetime"),
        *(
            ({"en": {"home.at": message}}, "uses :datetime")
            for space in SPACES
            for message in (
                f"Expires {{$at{space}:datetime}}",
                f"{{$at :datetime{space}dateLength=long}}",
                f"{{$at :datetime{space}}}",
            )
        ),
        *(
            ({"en": {"home.at": f"{{$at {mark}:{mark}datetime{mark}}}"}}, "uses :datetime")
            for mark in MARKS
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
        "{$at :x:time start_timeZone=|UTC|}",  # the option's name at the end of a longer one
        "Expires on {$at :date length=long} at {$at :time}",  # a date with a time
        "{$at :x:datetime}",  # a namespace's function
        "{$at :datetime:x}",  # the namespace
        "{$at :datetimes}",
        "{|:datetime|}",
    ],
)
def test_the_checks_accept(message: str) -> None:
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

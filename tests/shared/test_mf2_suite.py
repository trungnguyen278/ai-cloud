# SPDX-License-Identifier: MIT
"""The MessageFormat library, at the version that this repository pins, against the tests of
Unicode's working group, and the catalogs' module against the strings that ai-platform's example
messages give on every side (its catalogs/README.md, checks 4 and 5; its ADR-0020).
"""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from messageformat2 import Message
from messageformat2 import errors as mf2

from ai_cloud.shared.catalog import Catalog, babel_locale
from ai_cloud.shared.protocols import platform_dir

CATALOGS = platform_dir().parent / "catalogs"
SUITE = CATALOGS / "mf2-tests" / "tests"

# The suite's names for the errors (mf2-tests/README.md), as the library raises them.
ERRORS: dict[str, type[mf2.MessageFormatError]] = {
    "syntax-error": mf2.ParseError,
    "variant-key-mismatch": mf2.VariantKeyMismatch,
    "missing-fallback-variant": mf2.MissingFallbackVariant,
    "missing-selector-annotation": mf2.MissingSelectorAnnotation,
    "duplicate-declaration": mf2.DuplicateDeclaration,
    "duplicate-option-name": mf2.DuplicateOptionName,
    "duplicate-variant": mf2.DuplicateVariant,
    "unresolved-variable": mf2.UnresolvedVariable,
    "unknown-function": mf2.UnknownFunction,
    "bad-selector": mf2.BadSelector,
    "bad-operand": mf2.BadOperand,
    "bad-option": mf2.BadOption,
}


def cases(path: Path) -> list[dict[str, Any]]:
    """A file's tests, each with the file's defaults."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return [{**data.get("defaultTestProperties", {}), **test} for test in data["tests"]]


def values(case: dict[str, Any]) -> dict[str, Any]:
    return {
        param["name"]: moment(param["value"]) if param.get("type") == "datetime" else param["value"]
        for param in case.get("params", [])
    }


def moment(written: str) -> date:
    """A parameter of ``type`` ``datetime``, as the code gives one to a message: an instant, then
    its zone in brackets (RFC 9557, 3.4), in that zone; or a date, with or without a time, that
    has neither an offset nor a zone, as it is written (ai-platform's catalogs/README.md)."""
    when, bracket, zone = written.partition("[")
    if "T" not in when:
        return date.fromisoformat(written)
    at = datetime.fromisoformat(when)
    if not bracket:
        assert at.tzinfo is None, f"{written} is an instant without its zone"
        return at
    assert at.tzinfo is not None and zone.endswith("]"), f"{written} is no instant in a zone"
    return at.astimezone(ZoneInfo(zone.removesuffix("]")))


@pytest.mark.parametrize(
    ("written", "is_"),
    [
        ("2026-12-17T20:35:00Z[Asia/Ho_Chi_Minh]", datetime(2026, 12, 18, 3, 35)),
        ("2026-12-17T20:35:00+01:00[America/Los_Angeles]", datetime(2026, 12, 17, 11, 35)),
        ("2026-12-18T16:35:00", datetime(2026, 12, 18, 16, 35)),
        ("2026-12-18", date(2026, 12, 18)),
    ],
)
def test_a_moment_is_given_in_its_zone(written: str, is_: date) -> None:
    given = moment(written)
    if isinstance(given, datetime) and given.tzinfo is not None:
        assert given.tzinfo.key in written
        assert given.astimezone(UTC) == datetime.fromisoformat(written.partition("[")[0])
        given = given.replace(tzinfo=None)
    assert (type(given), given) == (type(is_), is_)


@pytest.mark.parametrize(
    "written", ["2026-12-17T20:35:00Z", "2026-12-17T20:35:00[Asia/Ho_Chi_Minh]"]
)
def test_an_instant_has_its_offset_and_its_zone(written: str) -> None:
    with pytest.raises(AssertionError, match="2026"):
        moment(written)


APPLY = [
    pytest.param(case, id=f"{path.relative_to(SUITE).as_posix()}-{index}")
    for path in sorted(SUITE.rglob("*.json"))
    for index, case in enumerate(cases(path))
    if ":test:" not in case["src"]  # the suite's own functions, which no library has
]


def test_the_suite_is_whole() -> None:
    # Fewer than these means that the pin of ai-platform lost a part of it.
    assert len(APPLY) >= 434


@pytest.mark.parametrize("case", APPLY)
def test_the_library_passes_the_suite(case: dict[str, Any]) -> None:
    errors: list[mf2.MessageFormatError] = []
    text = None
    try:
        text = Message(case["src"]).format(
            values(case),
            babel_locale(case["locale"]),
            on_error=errors.append,
            bidi_isolation=case.get("bidiIsolation", "none") == "default",
        )
    except mf2.MessageFormatError as error:
        errors.append(error)

    # The first error only, which is the one that a catalog falls back on: the specification lets
    # an implementation leave out the others, such as those that the first leads to (Unicode's
    # UTS #35, MessageFormat, "Errors", read 2026-12-15).
    expected = [ERRORS[error["type"]] for error in case.get("expErrors", [])]
    assert [type(error) for error in errors[:1]] == expected[:1]
    if "exp" in case:
        assert text == case["exp"]


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=f"{case['locale']}-{case['description']}-{index}")
        for index, case in enumerate(cases(CATALOGS / "example-tests.json"))
    ],
)
def test_the_examples_give_the_strings_of_every_side(case: dict[str, Any]) -> None:
    catalogs = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in (CATALOGS / "examples").glob("*.json")
    }
    catalog = Catalog(catalogs, [case["locale"]])
    assert catalog.languages[0] == case["locale"]
    format_ = catalog.text if case["bidiIsolation"] == "default" else catalog.plain_text
    assert format_(case["description"], **values(case)).encode() == case["exp"].encode()

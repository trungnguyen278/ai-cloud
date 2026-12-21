# SPDX-License-Identifier: MIT
"""Names, as the cloud shows and cleans them (ai-platform's ADR-0021; the app API's Names): the
characters that its code names, against the patterns of the pinned schema at every code point,
and the cleaning of a name that it did not check."""

import json
import random
import re
import sys
import unicodedata
from typing import Any

import pytest

from ai_cloud.shared.names import (
    BLANK,
    BREAKS,
    CANCEL_TAG,
    FLAG,
    FLAG_TAGS,
    NAME_MAX,
    REFUSED,
    SELECTORS,
    TAGS,
    WHITE_SPACE,
    cleaned,
    shown,
    trimmed,
)
from ai_cloud.shared.protocols import ecma_end, platform_dir, protocol_schema

NAME = protocol_schema("app", "name")

# The four patterns of $defs/name, in the order of the app API's four rules.
PATTERNS = [
    re.compile(ecma_end(rule["pattern"]))
    for rule in json.loads((platform_dir() / "app" / "schema.json").read_text(encoding="utf-8"))[
        "$defs"
    ]["name"]["allOf"]
]

RLO = chr(0x202E)  # the right-to-left override
ZWSP = chr(0x200B)  # the zero width space, which shows nothing
VS16 = chr(0xFE0F)  # the emoji variation selector
CR, LF = chr(0x0D), chr(0x0A)
IDEOGRAPHIC_SPACE, NBSP = chr(0x3000), chr(0x00A0)


def tags(letters: str) -> str:
    """``letters`` as tag characters, which name a flag's subdivision."""
    return "".join(chr(0xE0000 + ord(letter)) for letter in letters)


WALES = chr(FLAG) + tags("gbwls") + chr(CANCEL_TAG)


def refused_alone(rule: int, before: str = "") -> frozenset[int]:
    """The code points that the pattern of ``rule`` refuses, each alone after ``before``."""
    pattern = PATTERNS[rule - 1]
    return frozenset(
        code for code in range(sys.maxunicode + 1) if not pattern.search(before + chr(code))
    )


@pytest.mark.parametrize(
    ("rule", "before", "characters"),
    [
        pytest.param(1, "x", REFUSED, id="1-refused"),
        pytest.param(2, "", BLANK, id="2-blank"),
        pytest.param(3, "", SELECTORS, id="3-selectors"),
        pytest.param(4, "x", TAGS, id="4-tags"),
    ],
)
def test_the_characters_are_the_schema_s(
    rule: int, before: str, characters: frozenset[int]
) -> None:
    assert refused_alone(rule, before) == characters


def test_a_flag_s_tags_are_the_schema_s() -> None:
    flag = PATTERNS[3]
    taken = frozenset(
        code
        for code in TAGS
        if flag.search(chr(FLAG) + chr(code) * 3 + chr(CANCEL_TAG)) and code != CANCEL_TAG
    )
    assert taken == FLAG_TAGS
    letters = tags("gbwls")
    for count, valid in ((2, False), (3, True), (7, True), (8, False)):
        name = chr(FLAG) + (letters * 2)[:count] + chr(CANCEL_TAG)
        assert bool(flag.search(name)) is valid, count


def test_the_breaks_are_unicode_s_line_breaks_and_separators() -> None:
    """The bidi classes B and S, which end a paragraph or a segment (UAX #9), and the form feed
    and the line separator, which also break a line (the Unicode Standard, section 5.8)."""
    separating = {code for code in REFUSED if unicodedata.bidirectional(chr(code)) in ("B", "S")}
    assert separating | {0x0C, 0x2028} == BREAKS
    assert BREAKS <= REFUSED


@pytest.mark.parametrize(
    ("value", "shows"),
    [
        ("Linh" + CR + LF + "An", "Linh An"),
        ("Linh" + CR + CR + LF + "An", "Linh  An"),
        ("Linh" + LF + CR + "An", "Linh  An"),
        (" Linh" + chr(0x2028), " Linh "),
        (RLO + "Linh" + chr(0x2069), "Linh"),
        ("Linh" + chr(0) + chr(0x9F), "Linh"),
        (CR + LF + chr(0x2066) + ZWSP + " ", None),
        ("", None),
    ],
)
def test_a_value_shows_without_what_could_break_the_text_around_it(
    value: str, shows: str | None
) -> None:
    assert shown(value) == shows


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        pytest.param("x" * (NAME_MAX + 50), "x" * NAME_MAX, id="cut"),
        pytest.param("x" * (NAME_MAX - 1) + RLO + "y", "x" * (NAME_MAX - 1), id="cut-first"),
        pytest.param("Linh" + CR + LF + "An", "Linh An", id="break"),
        pytest.param(RLO + "Linh", "Linh", id="override"),
        pytest.param(" Linh ", "Linh", id="trimmed"),
        pytest.param(CR + LF + "Linh" + CR, "Linh", id="trimmed-once-shown"),
        pytest.param(" " + tags("x") + "Linh", "Linh", id="trimmed-once-untagged"),
        pytest.param("x" * (NAME_MAX - 1) + "  y", "x" * (NAME_MAX - 1), id="cut-then-trimmed"),
        pytest.param("  " + "x" * NAME_MAX, "x" * (NAME_MAX - 2), id="cut-before-trimmed"),
        pytest.param("Linh " + VS16, "Linh " + VS16, id="end-trimmed-of-white-space-only"),
        pytest.param(ZWSP + "Linh", ZWSP + "Linh", id="blank-not-white-space-stays"),
        pytest.param(ZWSP * 3, None, id="nothing-shows"),
        pytest.param(" " + chr(0x2800), None, id="blank"),
        pytest.param("", None, id="empty"),
        pytest.param("Bi" + tags("hi") + chr(CANCEL_TAG), "Bi", id="tags-alone"),
        pytest.param(WALES, WALES, id="flag"),
        pytest.param(chr(FLAG) + tags("gb") + chr(CANCEL_TAG), chr(FLAG), id="flag-short"),
        pytest.param(chr(FLAG) + tags("gbwlsxyz") + chr(CANCEL_TAG), chr(FLAG), id="flag-long"),
        pytest.param(chr(FLAG) + tags("GBWLS") + chr(CANCEL_TAG), chr(FLAG), id="flag-capitals"),
        pytest.param(chr(FLAG) + tags("gbwls") + " Bi", chr(FLAG) + " Bi", id="flag-unclosed"),
        pytest.param(VS16 + "Bi", "Bi", id="selector-first"),
        pytest.param(chr(0) + VS16 + "Bi", "Bi", id="selector-first-once-shown"),
        pytest.param("Bi" + VS16 * 3, "Bi" + VS16, id="selectors"),
        pytest.param("Bi" + VS16 + tags("x") + VS16, "Bi" + VS16, id="selectors-once-untagged"),
        pytest.param(WALES + VS16, WALES + VS16, id="selector-after-flag"),
    ],
)
def test_a_name_from_outside_is_cleaned(name: str, kept: str | None) -> None:
    assert cleaned(name) == kept


def test_white_space_is_unicode_s_and_shows_nothing() -> None:
    """Unicode 18.0's White_Space is Python's ``str.isspace`` but for the four information
    separators, which Python reads as space (PropList-18.0.0.txt, and the documentation of
    ``str.isspace``, Python 3.14)."""
    spaces = {code for code in range(sys.maxunicode + 1) if chr(code).isspace()}
    assert spaces == WHITE_SPACE | set(range(0x1C, 0x20))
    assert WHITE_SPACE.isdisjoint(range(0x1C, 0x20))
    assert WHITE_SPACE <= BLANK


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        pytest.param(" Linh ", "Linh", id="spaces"),
        pytest.param(
            IDEOGRAPHIC_SPACE + NBSP + "Linh" + NBSP + IDEOGRAPHIC_SPACE, "Linh", id="all"
        ),
        pytest.param(" " + VS16 + " " + VS16 + "Linh", "Linh", id="selectors-at-start"),
        pytest.param("Linh" + VS16 + " ", "Linh" + VS16, id="selector-at-end-stays"),
        pytest.param("Linh " + VS16, "Linh " + VS16, id="white-space-before-a-selector-stays"),
        pytest.param("Linh Nguyen", "Linh Nguyen", id="inside-stays"),
        pytest.param(ZWSP + "Linh" + ZWSP, ZWSP + "Linh" + ZWSP, id="blank-stays"),
        pytest.param(" " + VS16 + " ", "", id="nothing-left"),
    ],
)
def test_a_name_is_trimmed_of_white_space_and_selectors_at_its_start_and_white_space_at_its_end(
    name: str, kept: str
) -> None:
    assert trimmed(name) == kept


def _names_of(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [
            name
            for field, inner in value.items()
            for name in (
                [inner]
                if field in ("name", "display_name", "label", "session_label")
                and isinstance(inner, str)
                else _names_of(inner)
            )
        ]
    if isinstance(value, list):
        return [name for inner in value for name in _names_of(inner)]
    return []


def _vector_names() -> list[str]:
    content = json.loads(
        (platform_dir().parent / "vectors" / "validating.json").read_text(encoding="utf-8")
    )
    return [
        name
        for vector in content["vectors"]
        if vector["protocol"] == "app" and "text" in vector
        for name in _names_of(json.loads(vector["text"]))
    ]


def _random_names() -> list[str]:
    """Names of the characters at and beside the edges of each rule, and of a flag."""
    alphabet = [
        *map(ord, "aZ ~"),
        0x00, 0x09, 0x0A, 0x0D, 0x1C, 0x1F, 0x20, 0x7E, 0x7F, 0x85, 0x9F, 0xA0, 0xAD,
        0x05D0, 0x0627, 0x061B, 0x061C, 0x061D, 0x1EA1, 0x2800, 0x3164, 0xFEFF,
        0x180A, 0x180B, 0x180D, 0x180E, 0x180F, 0x1810,
        0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2010,
        0x2027, 0x2028, 0x2029, 0x202A, 0x202E, 0x202F, 0x2065, 0x2066, 0x2069, 0x206A,
        0xFDFF, 0xFE00, 0xFE0F, 0xFE10, 0xE00FF, 0xE0100, 0xE01EF, 0xE01F0,
        0x1F3F3, FLAG, 0x1F3F5, 0x1F600,
        0xDFFFF, 0xE0000, 0xE0001, 0xE0020, 0xE002F, 0xE0030, 0xE0039, 0xE003A,
        0xE0041, 0xE0060, 0xE0061, 0xE007A, 0xE007B, 0xE007E, CANCEL_TAG, 0xE0080,
    ]  # fmt: skip
    flag_tags = sorted(FLAG_TAGS)
    pick = random.Random(21)
    names = []
    for _ in range(4000):
        name = "".join(chr(pick.choice(alphabet)) for _ in range(pick.randrange(12)))
        if pick.random() < 0.5:  # a flag, of 0 to 9 tags, closed or not, somewhere in it
            flag = chr(FLAG) + "".join(
                chr(pick.choice(flag_tags)) for _ in range(pick.randrange(10))
            )
            flag += chr(CANCEL_TAG) if pick.random() < 0.8 else ""
            at = pick.randrange(len(name) + 1)
            name = name[:at] + flag + name[at:]
        if pick.random() < 0.1:  # one whose edge the cut moves
            name = "x" * pick.randrange(NAME_MAX - 12, NAME_MAX + 2) + name
        names.append(name)
    return names


def test_a_cleaned_name_meets_every_rule_and_a_name_that_does_stays() -> None:
    names = _vector_names() + _random_names()
    assert any(NAME.problem(name) is None for name in names)
    assert any(NAME.problem(name) is not None for name in names)
    for name in names:
        kept = cleaned(name)
        if NAME.problem(name) is None:
            assert kept == trimmed(name), ascii(name)
        elif shown(name[:NAME_MAX]) is None:
            assert kept is None, ascii(name)
        else:
            assert kept is not None and NAME.problem(kept) is None, ascii(name)
            assert cleaned(kept) == kept, ascii(name)
        if kept is not None:
            assert NAME.problem(kept) is None, ascii(name)
            assert kept == trimmed(kept), ascii(name)

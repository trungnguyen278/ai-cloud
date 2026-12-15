# SPDX-License-Identifier: MIT
"""``Accept-Language``, as browsers write it and as anyone may (RFC 9110, section 12.5.4)."""

from typing import Any

import pytest

from ai_cloud.shared import languages
from ai_cloud.shared.languages import accepted_languages

# The tag of RFC 5646's 35 characters (4.4.1, figure 7): a language, a script, a region and two
# variants, each the longest.
LONGEST = "abcdefgh-Hant-419-variant1-variant2"


@pytest.mark.parametrize(
    ("fields", "tags"),
    [
        (["vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7"], ["vi-VN", "vi", "en-US", "en"]),  # Chrome
        (["da, en-gb;q=0.8, en;q=0.7"], ["da", "en-gb", "en"]),  # the RFC's example
        (["en;q=0.2, vi;q=0.9, fr"], ["fr", "vi", "en"]),
        (["en;q=0.5, vi;q=0.5, fr;q=0.5"], ["en", "vi", "fr"]),
        (["en;q=0, vi;q=0.001"], ["vi"]),
        (["en;q=0.000, vi ; q=1.000"], ["vi"]),
        (["en ;\tQ=0.1\t, vi"], ["vi", "en"]),
        (["en;q=0.5", "vi"], ["vi", "en"]),  # two fields are one list
        (["zh-Hant-TW, sl-rozaj-biske"], ["zh-Hant-TW", "sl-rozaj-biske"]),
        (["*, vi;q=0.5"], ["vi"]),
        (["", " , ,vi,"], ["vi"]),
        ([], []),
    ],
)
def test_the_languages_come_in_the_order_they_are_preferred(
    fields: list[str], tags: list[str]
) -> None:
    assert accepted_languages(fields, most=10, longest=35) == tags


@pytest.mark.parametrize(
    "element",
    [
        "en;q=2",
        "en;q=-1",
        "en;q=1.001",
        "en;q=0.1234",
        "en;q=1.0000",
        "en;q=nan",
        "en;q=",
        "en;q",
        "en;level=1",
        "en;q=0.5;q=1",
        "en_US",
        "en-",
        "-en",
        "e n",
        "123",
        "englishes",
        "en\x00",
        "\xff",
        "<script>",
    ],
)
def test_a_malformed_element_counts_for_nothing(element: str) -> None:
    assert accepted_languages([f"{element},vi;q=0.1"], most=10, longest=35) == ["vi"]


def test_no_more_elements_are_read_than_the_limit() -> None:
    assert accepted_languages(["a,b,c"], most=3, longest=35) == ["a", "b", "c"]
    assert accepted_languages(["a;q=0.1,b", "c;q=0.2,d"], most=3, longest=35) == ["b", "c", "a"]
    assert accepted_languages(["x;q=0,*,vi"], most=2, longest=35) == []


def test_a_longer_tag_is_skipped_never_cut() -> None:
    assert len(LONGEST) == 35
    assert accepted_languages([f"{LONGEST},vi"], most=10, longest=35) == [LONGEST, "vi"]
    assert accepted_languages([f"{LONGEST},vi"], most=10, longest=34) == ["vi"]
    # Cut to 35 characters, this one would be the one above.
    assert accepted_languages([f"{LONGEST}-x,vi"], most=10, longest=35) == ["vi"]
    # With a weight of three decimals and a space wherever RFC 9110 lets one be.
    field = f"en, {LONGEST} ; q=0.001 ,vi;q=0.5"
    assert accepted_languages([field], most=10, longest=35) == ["en", "vi", LONGEST]


@pytest.mark.parametrize(
    "text",
    [
        "abcdefgh-" * 1_111_111 + "a",  # a tag of 10 MB
        f"{LONGEST}{' ' * 1_000_000};q=1",
        f" {LONGEST}  ; q=0.001 ",  # one space too many
        "en-" * 500_000,
        "a," * 700_000,
        " " * 1_000_000,
        "en;" * 400_000,
    ],
)
def test_nothing_long_reaches_the_parser(monkeypatch: Any, text: str) -> None:
    """What a field costs is what is parsed, whatever the machine's speed."""
    pattern = languages._ELEMENT
    parsed: list[str] = []

    class Parser:
        def fullmatch(self, element: str) -> Any:
            parsed.append(element)
            return pattern.fullmatch(element)

    monkeypatch.setattr(languages, "_ELEMENT", Parser())
    assert len(accepted_languages([text, "vi"], most=10, longest=35)) <= 10
    assert len(parsed) <= 10
    assert max(map(len, parsed)) <= len(f" {LONGEST} ; q=0.001 ")

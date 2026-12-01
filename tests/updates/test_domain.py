# SPDX-License-Identifier: MIT
"""The lowest versions that the cloud allows, and the versions that it compares with them
(platform/protocols/cloud/README.md, Update required). ``platform/vectors/versions.json``
holds SemVer's order: tests/shared/test_vectors.py runs it."""

import pytest

from ai_cloud.updates.domain.errors import Refused
from ai_cloud.updates.domain.lowests import Lowests, link_major, link_version, software_version
from ai_cloud.updates.domain.versions import LONGEST, Version, read_version

# Versions.


def test_a_version_is_read_up_to_the_longest_that_the_protocols_carry() -> None:
    longest = "1.0.0-" + "a" * (LONGEST - len("1.0.0-"))
    assert read_version(longest) == Version(1, 0, 0, (longest[6:],))
    assert read_version(longest + "a") is None


def test_a_version_is_written_as_semver_writes_it_without_its_build_metadata() -> None:
    read = read_version("1.20.3-rc.1.x-y+build.7")
    assert read == Version(1, 20, 3, ("rc", 1, "x-y"))
    assert str(read) == "1.20.3-rc.1.x-y"
    assert str(read_version("0.4.0+exp.sha.5114f85")) == "0.4.0"


def test_a_version_is_compared_with_versions_only() -> None:
    assert Version(1, 0, 0).__lt__("1.0.0") is NotImplemented
    with pytest.raises(TypeError):
        assert Version(1, 0, 0) < "2.0.0"  # type: ignore[operator]


# Lowests.

LOWESTS = Lowests(
    link={3: 8},
    software={("robot", "concept-v0"): Version(0, 5, 0)},
)


def test_a_minor_below_its_major_s_lowest_is_refused() -> None:
    assert not LOWESTS.allows_link(3, 7)
    assert LOWESTS.allows_link(3, 8)
    assert LOWESTS.allows_link(3, 9)
    # A major with no lowest allows all its minors.
    assert LOWESTS.allows_link(4, 0)


@pytest.mark.parametrize(
    ("software", "allowed"),
    [
        ("0.4.9", False),
        ("0.5.0-rc.1", False),  # a pre-release is below its release
        ("0.5.0", True),
        ("0.5.0+build.1", True),  # build metadata does not count
        ("0.10.0", True),
        ("v0.6.0", False),  # SemVer cannot read it: below every lowest
        ("", False),
    ],
)
def test_software_below_its_model_s_lowest_is_refused(software: str, allowed: bool) -> None:
    assert LOWESTS.allows_software("robot", "concept-v0", software) is allowed


def test_a_kind_and_model_with_no_lowest_are_held_to_none() -> None:
    assert LOWESTS.allows_software("robot", "concept-v1", "0.0.1")
    assert LOWESTS.allows_software("speaker", "concept-v0", "v-not-semver")


@pytest.mark.parametrize(
    ("text", "version"), [("3.8", (3, 8)), ("3.10", (3, 10)), ("999.0", (999, 0))]
)
def test_a_version_of_the_cloud_link_is_major_dot_minor(
    text: str, version: tuple[int, int]
) -> None:
    assert link_version(text) == version


@pytest.mark.parametrize("text", ["3", "3.8.0", "v3.8", "3.8\n", "1000.0", "3.", ".8", "३.८"])
def test_another_version_of_the_cloud_link_is_refused(text: str) -> None:
    with pytest.raises(Refused) as refused:
        link_version(text)
    assert text not in str(refused.value)


@pytest.mark.parametrize(("text", "major"), [("3", 3), ("03", 3), ("999", 999)])
def test_a_major_of_the_cloud_link_is_up_to_three_digits(text: str, major: int) -> None:
    assert link_major(text) == major


# The range of the column a major is stored in is wider than three digits, and int() reads
# signs, spaces and other scripts' digits.
@pytest.mark.parametrize("text", ["1000", "40000", "abc", "", "3.8", "-3", "+3", " 3", "3\n", "३"])
def test_another_major_of_the_cloud_link_is_refused(text: str) -> None:
    with pytest.raises(Refused) as refused:
        link_major(text)
    assert not text.strip() or text.strip() not in str(refused.value)


def test_a_lowest_software_is_a_version_that_semver_reads() -> None:
    assert software_version("1.4.0+build") == Version(1, 4, 0)
    with pytest.raises(Refused) as refused:
        software_version("1.4")
    assert "1.4" not in str(refused.value)

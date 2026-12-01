# SPDX-License-Identifier: MIT
"""Versions as SemVer 2.0.0 reads and orders them (semver.org/spec/v2.0.0.html, read
2026-12-01), as the cloud compares a device's software with the lowest that it allows for the
device's kind and model (platform/protocols/cloud/README.md, Update required).

SemVer reads a version as its grammar has it: in ASCII, with no ``v`` and no leading zero.
Its numbers compare as integers of any size, and its build metadata does not count (§10,
§11). ``platform/vectors/versions.json`` holds the cases on which libraries differ.
"""

import re
from dataclasses import dataclass
from functools import total_ordering

# The longest version that the cloud link carries: $defs/software and $defs/semver.
LONGEST = 64

# SemVer's grammar, its Backus-Naur form, in ASCII classes only: a \d would take digits
# beyond ASCII. fullmatch takes no final newline, where a $ would.
_NUMBER = "0|[1-9][0-9]*"
_IDENTIFIER = f"(?:{_NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_VERSION = re.compile(
    rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})"
    rf"(?:-({_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


@total_ordering
@dataclass(frozen=True)
class Version:
    """A version that SemVer reads, without its build metadata, which does not count: two
    versions are equal when their precedence is (§10, §11)."""

    major: int
    minor: int
    patch: int
    # Its pre-release identifiers, each a number or text; none for a release.
    pre_release: tuple[int | str, ...] = ()

    def __str__(self) -> str:
        """The version as SemVer writes it."""
        release = f"{self.major}.{self.minor}.{self.patch}"
        if not self.pre_release:
            return release
        return f"{release}-{'.'.join(str(each) for each in self.pre_release)}"

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Version):
            return NotImplemented
        return self._precedence() < other._precedence()

    def _precedence(self) -> tuple[int, int, int, tuple[tuple[int, int | str] | int, ...]]:
        """What orders versions (§11): their numbers; then a pre-release below its release;
        then the pre-release identifiers one by one, numbers as numbers and below text, text
        in ASCII's order, and more of them above fewer when those before are equal."""
        if not self.pre_release:
            return self.major, self.minor, self.patch, (1,)
        identifiers = tuple(
            (0, each) if isinstance(each, int) else (1, each) for each in self.pre_release
        )
        return self.major, self.minor, self.patch, (0, *identifiers)


def read_version(text: str) -> Version | None:
    """``text`` as SemVer reads it; None if it cannot."""
    if len(text) > LONGEST:
        return None
    matched = _VERSION.fullmatch(text)
    if matched is None:
        return None
    major, minor, patch, pre_release = matched.groups()
    identifiers = () if pre_release is None else pre_release.split(".")
    return Version(
        int(major),
        int(minor),
        int(patch),
        # The grammar takes ASCII only, so a numeric identifier is ASCII digits, and the
        # others hold a letter or a hyphen.
        tuple(int(each) if each.isdigit() else each for each in identifiers),
    )

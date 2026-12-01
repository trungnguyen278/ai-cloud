# SPDX-License-Identifier: MIT
"""The lowest versions that the cloud allows (platform/protocols/cloud/README.md, Update
required): of the cloud link, a minor for each major that it speaks; and of the software, for
each kind and model of device, which a device's hello names. The cloud refuses a hello below
either with ``bye`` ``update_required``, and ends the sessions that a raised lowest refuses.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from ai_cloud.updates.domain.errors import Refused
from ai_cloud.updates.domain.versions import Version, read_version

# The cloud link's $defs/version: major.minor, up to three digits each.
_LINK_VERSION = re.compile(r"([0-9]{1,3})\.([0-9]{1,3})")
_LINK_MAJOR = re.compile(r"[0-9]{1,3}")


@dataclass(frozen=True)
class Lowests:
    """The lowests that the cloud allows, of those it was asked for. A major with no lowest
    allows all its minors, and a kind and model with no lowest are held to none."""

    # The lowest minor of each major of the cloud link.
    link: Mapping[int, int]
    # The lowest software of each kind and model.
    software: Mapping[tuple[str, str], Version]

    def allows_link(self, major: int, minor: int) -> bool:
        """Whether a hello of the cloud link ``major.minor`` is at or above the lowest."""
        return minor >= self.link.get(major, 0)

    def allows_software(self, kind: str, model: str, software: str) -> bool:
        """Whether ``software`` is at or above the lowest of its kind and model. A software
        that SemVer cannot read is below every lowest."""
        lowest = self.software.get((kind, model))
        if lowest is None:
            return True
        version = read_version(software)
        return version is not None and version >= lowest


def link_major(text: str) -> int:
    """A major version of the cloud link, as its $defs/version writes it: up to three
    digits. ``Refused`` if it is not one."""
    if _LINK_MAJOR.fullmatch(text) is None:
        raise Refused("a major version of the cloud link is up to three digits")
    return int(text)


def link_version(text: str) -> tuple[int, int]:
    """The major and the minor of a version of the cloud link, written ``major.minor``;
    ``Refused`` if it is not one."""
    matched = _LINK_VERSION.fullmatch(text)
    if matched is None:
        raise Refused("a version of the cloud link is major.minor")
    return int(matched[1]), int(matched[2])


def software_version(text: str) -> Version:
    """A lowest software, as SemVer reads it; ``Refused`` if it cannot."""
    version = read_version(text)
    if version is None:
        raise Refused("a lowest software is a version that SemVer 2.0.0 reads")
    return version

# SPDX-License-Identifier: MIT
"""The update channels' files, and the release that each offers a device, as the devices
choose it (platform/protocols/updates/README.md: The channel file, Choosing a release; the
cloud link 3.9, Update notices).

A channel's file lists its releases, each for a kind and a model of device. Of those for the
device's kind and model, it offers the device the highest whose version is above the
device's software and whose ``from``, if any, the software is at or above; of those of the
same precedence, the first listed. A software that SemVer cannot read is below every version,
so that only a release without ``from`` installs over it. ``platform/vectors/choosing.json``
holds the cases. The cloud chooses so, whatever the release's phase, to announce the version
that the device reports as ``available``, and to give the app its release notes.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ai_cloud.updates.domain.versions import Version, read_version

# The update channels' protocol, whose schema checks a file: platform/protocols/updates.
PROTOCOL = "updates"
# The largest file that a reader takes, the bound itself included (The channel file).
LARGEST_FILE = 4 * 1024 * 1024


@dataclass(frozen=True)
class Release:
    """What the cloud uses of a release: whom it is for, its version, the lowest software
    that it installs over, and the address of its notes."""

    kind: str
    model: str
    # Its version as the file writes it, which the device reports, and as SemVer reads it.
    version: str
    precedence: Version
    since: Version | None
    notes: str | None


@dataclass(frozen=True)
class ChannelFile:
    """A channel's file, as its reader last took it: its channel, and its releases by kind
    and model, each in the file's order."""

    channel: str
    releases: Mapping[tuple[str, str], Sequence[Release]]

    @classmethod
    def read(cls, file: Mapping[str, Any]) -> ChannelFile:
        """A file that its schema passed (``$defs/from_publisher``): what the cloud uses of
        it, and nothing that it does not know (REL-5)."""
        releases: dict[tuple[str, str], list[Release]] = {}
        for each in file["releases"]:
            since = each.get("from")
            release = Release(
                kind=each["kind"],
                model=each["model"],
                version=each["version"],
                # The schema's pattern is SemVer's grammar: both read the same versions.
                precedence=_version(each["version"]),
                since=None if since is None else _version(since),
                notes=each.get("notes"),
            )
            releases.setdefault((release.kind, release.model), []).append(release)
        return cls(file["channel"], {model: tuple(found) for model, found in releases.items()})

    def offered(self, channel: str, kind: str, model: str, software: str) -> Release | None:
        """The release that the file offers a device of ``kind`` and ``model`` that runs
        ``software`` and follows ``channel``; None if none passes, or if the file is of
        another channel (Choosing a release)."""
        if channel != self.channel:
            return None
        current = read_version(software)
        chosen: Release | None = None
        for release in self.releases.get((kind, model), ()):
            if current is not None and not release.precedence > current:
                continue
            if release.since is not None and (current is None or current < release.since):
                continue
            if chosen is None or release.precedence > chosen.precedence:
                chosen = release
        return chosen

    def release(self, kind: str, model: str, version: str) -> Release | None:
        """The release of ``version``, by its precedence, that the file lists for ``kind`` and
        ``model``: the first listed, as Choosing a release takes it among equals."""
        wanted = read_version(version)
        if wanted is None:
            return None
        for release in self.releases.get((kind, model), ()):
            if release.precedence == wanted:
                return release
        return None


def announced(
    file: ChannelFile, channel: str, kind: str, model: str, software: str, available: str | None
) -> str | None:
    """The version to announce to a device that reports ``available``: the one that the
    file offers it, if it is above ``available``, or the device reports none (Update
    notices)."""
    release = file.offered(channel, kind, model, software)
    if release is None:
        return None
    reported = None if available is None else read_version(available)
    if reported is not None and not release.precedence > reported:
        return None
    return release.version


def _version(text: str) -> Version:
    version = read_version(text)
    if version is None:
        raise ValueError("a version that the schema passed is not SemVer's")
    return version

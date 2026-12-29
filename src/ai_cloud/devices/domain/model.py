# SPDX-License-Identifier: MIT
"""The devices' types and rules, without I/O (ai-platform ADR-0012 and ADR-0013, and its app
API 1.5).

A device belongs to a home, not to the person who added it. What binds it there is the
cloud's record of its identifier, which it made itself, and of its key, which its
registration carried. The owner or a member of the home asks for a challenge, which the
device signs with that key at set-up, and the app relays: the challenge carries the home,
which the device never learns, and works once. The app relays the device's own name with it,
which the device keeps in the home until the owner or a member renames it.
"""

import hashlib
import re
import secrets
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Any, Protocol
from uuid import UUID

from ai_cloud.devices.domain.holds import UNRECORDED, Bond
from ai_cloud.shared.etags import weak_etag

# Random bytes in a challenge (the app API's $defs/challenge).
CHALLENGE_BYTES = 32
# The update requests that a device may take, as the app API's actions name them (1.11,
# Reading a home's devices).
ACTIONS = ("install", "cancel", "configure")
# A device's identifier, as the protocols write a UUID: in either case (RFC 9562, 4).
_IDENTIFIER = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


@dataclass(frozen=True)
class DeviceKey:
    """A device's public key, as its registration carried it."""

    # Its JWK thumbprint (RFC 7638), which the device's assertions name as their kid.
    thumbprint: str
    # The JWK: kty, crv, x and y (RFC 7518, 6.2.1).
    jwk: dict[str, str]


@dataclass(frozen=True)
class Description:
    """What a device says it is, in its hello on the cloud link (The session, hello)."""

    # Its kind, such as robot.
    kind: str
    # Its model, as its maker names it.
    model: str
    # The version of its software.
    software: str


@dataclass(frozen=True)
class Install:
    """An install under way, or the last one, if it failed (the cloud link 3.9, Updates)."""

    # The version it installs, which SemVer reads.
    version: str
    # waiting, downloading, installing, restarting or failed; one the cloud does not know is
    # under way.
    state: str
    # Why it waits, with waiting: idle or charger, from 3.9; one the cloud does not know is a
    # wait.
    waiting_for: str | None
    # How far it is, in whole percent, when the device knows it.
    progress: int | None
    # Why it failed, with failed.
    error: str | None


# The names of the choices that a device's owner makes of its updates: ``Choices``'s fields.
CHOICES = frozenset({"channel", "automatic"})


@dataclass(frozen=True)
class Choices:
    """The choices that a device's owner makes of its updates, on the device or with
    ``update.configure``, by the names that the device gives them in ``defaults`` (the cloud
    link 3.12, A device that lost its data). Each is None while there is none."""

    channel: str | None = None
    automatic: bool | None = None

    def only(self, names: Collection[str]) -> Choices:
        """Those that ``names`` names, each one of ``CHOICES``."""
        return Choices(**{name: getattr(self, name) for name in names})

    def without(self, names: Collection[str]) -> Choices:
        """Those that ``names`` does not name."""
        return self.only(CHOICES.difference(names))

    def fields(self) -> dict[str, Any]:
        """The choices there are, by their names, as the cloud link writes them."""
        return {name: value for name, value in vars(self).items() if value is not None}


@dataclass(frozen=True)
class UpdateReport:
    """A device's updates, as it reports them on the cloud link from 3.8 (Updates): only the
    fields that the cloud knows, so that what it keeps and serves of a device stays bounded
    (SEC-14). Each is None while the device gives none."""

    # The update channel that it follows.
    channel: str | None
    # The channels that it can follow, its channel among them: from 3.9.
    channels: tuple[str, ...] | None
    # Whether it installs updates by itself.
    automatic: bool | None
    # The newest version that its channel offers, when newer than its software.
    available: str | None
    install: Install | None
    # Its owner's choices that it holds only as its defaults: from 3.12. They are the report's
    # own: neither the registry, which keeps the owner's choices beside it, nor the app has
    # them.
    defaults: frozenset[str] = frozenset()

    @classmethod
    def read(cls, update: Mapping[str, Any]) -> UpdateReport:
        """What the cloud keeps of a valid ``update``: the fields that it knows, and none
        other."""
        install = update.get("install")
        channels = update.get("channels")
        return cls(
            channel=update.get("channel"),
            channels=None if channels is None else tuple(channels),
            automatic=update.get("automatic"),
            available=update.get("available"),
            install=None
            if install is None
            else Install(
                version=install["version"],
                state=install["state"],
                waiting_for=install.get("waiting_for"),
                # $defs/install: an integer, which JSON Schema also reads in a number such as
                # 42.0.
                progress=None if install.get("progress") is None else int(install["progress"]),
                error=install.get("error"),
            ),
            defaults=CHOICES.intersection(update.get("defaults", ())),
        )

    def chosen(self) -> Choices:
        """The choices that it reports as its owner's: those that it does not name in
        ``defaults``."""
        return Choices(self.channel, self.automatic).without(self.defaults)

    def fields(self) -> dict[str, Any]:
        """The report as JSON, as the registry keeps it and the app API writes it: the fields
        given, but for ``defaults``, which only the cloud reads."""
        said: dict[str, Any] = {
            name: value
            for name, value in (
                ("channel", self.channel),
                ("channels", None if self.channels is None else list(self.channels)),
                ("automatic", self.automatic),
                ("available", self.available),
            )
            if value is not None
        }
        if self.install is not None:
            install = self.install
            said["install"] = {"version": install.version, "state": install.state} | {
                name: value
                for name, value in (
                    ("waiting_for", install.waiting_for),
                    ("progress", install.progress),
                    ("error", install.error),
                )
                if value is not None
            }
        return said


@dataclass(frozen=True)
class Kept:
    """The owner's choices that the cloud keeps of a device, to give them back to it after it
    lost its data: those of its updates (the cloud link 3.12, A device that lost its data). It
    keeps no Drop In setting to give back, since 3.18: a turn-off on the device may never have
    reached the cloud (Drop In; ai-platform's ADR-0035, decision 2)."""

    update: Choices = Choices()


# The safety class that a Drop In needs, besides the device's own setting, which the cloud
# never sets (the cloud link 3.15, Drop In; Capabilities).
PRIVACY = "privacy"


@dataclass(frozen=True)
class Reported:
    """What a device reports of itself that the registry keeps, besides what it is: its
    updates, its Drop In setting, the safety classes that its owner allows, and whether set-up
    is open on it. In a hello, each that it lacks the device no longer has; in a
    device.changed, each None stays as it was."""

    update: UpdateReport | None = None
    # Whether its Drop In is on: the cloud reads no default, since it gives none back (the
    # cloud link 3.18, Drop In).
    drop_in: bool | None = None
    allowed_classes: tuple[str, ...] | None = None
    setup: bool | None = None


@dataclass(frozen=True)
class Carried:
    """What a session's version carries of a device's reports, which a device.changed of it
    corrects: its updates from the cloud link 3.8, its Drop In setting from 3.15 and whether
    set-up is open from 3.16. The cloud holds none of one that it does not carry, nor the
    owner's choices of an update that it cannot report (The session, hello: A resuming hello;
    ai-platform's ADR-0035, decision 1)."""

    update: bool
    drop_in: bool
    setup: bool


class Allowed(Protocol):
    """The lowest versions that the cloud allows, which the updates module keeps (the cloud
    link 3.8, Update required)."""

    def allows_link(self, major: int, minor: int) -> bool:
        """Whether a hello of the cloud link ``major.minor`` is at or above the lowest."""
        ...

    def allows_software(self, kind: str, model: str, software: str) -> bool:
        """Whether ``software`` is at or above the lowest of its kind and model."""
        ...


@dataclass(frozen=True)
class Device:
    """A device in a home."""

    # The identifier the device made itself (ai-platform ADR-0004).
    id: UUID
    home_id: UUID
    # When it was registered into the home. A device removed and registered again is a new
    # registration, with a time of its own.
    create_time: datetime
    # What its latest hello said it is; None until its first.
    description: Description | None
    # Its name in the home, which people see: None for one that an app of the app API 1.4
    # registered, until someone names it.
    name: str | None
    # Its version, which its name alone changes: its connections, its hello and its updates
    # do not, so that a rename does not race the device.
    version: int
    # The version of the cloud link that its latest hello spoke, as major and minor: None
    # until its first, and for one kept before the cloud link 3.8, until its next.
    link: tuple[int, int] | None = None
    # The version of its latest session, as major and minor, which says what the device
    # reports and what it can be asked: None until its first (the app API 1.23, Reading a
    # home's devices). A hello that resumes a session keeps its version, which may be below
    # the hello's.
    session_link: tuple[int, int] | None = None
    # Its updates, as its latest hello or device.changed reported them: None while it
    # reports none.
    update: UpdateReport | None = None
    # Its Drop In setting, on or off, as its latest hello or device.changed reported it: None
    # while it reports none, as a device that takes no Drop In does (the cloud link 3.15).
    drop_in: bool | None = None
    # The safety classes that its owner allows, as its latest hello or device.changed reported
    # them: None for one kept before the cloud kept them, until its next hello.
    allowed_classes: tuple[str, ...] | None = None
    # Whether set-up is open on it, as its latest hello or device.changed reported it: None
    # while it reports none, as a device that does not open set-up on request does (the cloud
    # link 3.16, Opening set-up).
    setup: bool | None = None
    # What the cloud keeps of the registration that bound it into its home, and whether it
    # holds it for its home (the cloud link 3.17, Held for its home): none recorded for one
    # bound before.
    bond: Bond = UNRECORDED

    @property
    def etag(self) -> str:
        return weak_etag(self.version)

    @property
    def held(self) -> bool:
        """Whether the cloud holds it for its home, which its people confirm (the app API 1.21,
        Confirming a held device). It changes no ETag."""
        return self.bond.held

    @property
    def privacy_allowed(self) -> bool:
        """Whether its owner allows its ``privacy`` class, which a Drop In needs, as it last
        reported (the app API 1.17, Reading a home's devices: drop_in)."""
        return self.allowed_classes is not None and PRIVACY in self.allowed_classes


@dataclass(frozen=True)
class Target:
    """What the cloud knows of a device that a person of its home would drop in on, in the
    order in which the app API 1.17 answers its problems (Dropping in)."""

    device_id: UUID
    # Its name, if it has one, which the Drop In's record keeps as it was then.
    name: str | None
    # Whether it takes Drop Ins (takes_drop_ins); then whether its setting is on, and whether
    # its owner allows its privacy class, as it last reported.
    takes: bool
    on: bool
    allowed: bool
    # The connection that holds its session, if its control channel is open.
    connection: UUID | None


@dataclass(frozen=True)
class Held:
    """The conversation that the cloud holds with a device, as the module that opened it keeps
    it: whether the device has joined its room yet, and whether it is a Drop In, which ends
    ``not_allowed`` as its device leaves its home, where another ends ``error`` (Drop In,
    Ending; Ending)."""

    conversation: UUID
    started: bool
    drop_in: bool


@dataclass(frozen=True)
class Shown:
    """A device as the app sees it: the registry's record, whether its control channel is
    open now, and whether it must update."""

    device: Device
    connected: bool
    # Whether the cloud would refuse the device's latest hello now: it must update before it
    # works with the cloud again. False until its first hello.
    required: bool
    # The address of the release notes of the version that the device reports as available,
    # from its channel's file, if the file gives one.
    notes: str | None = None
    # Whether the app sees its Drop In: the service allows Drop In, and the device takes them
    # (the app API 1.17, Reading a home's devices: drop_in).
    drop_in: bool = False


@dataclass(frozen=True)
class HeldKey:
    """A key the cloud holds, and the device that holds it."""

    device_id: UUID
    # The JWK: kty, crv, x and y.
    jwk: dict[str, str]


@dataclass(frozen=True)
class DeviceToken:
    """An access token for a device, and the seconds it is valid."""

    access_token: str
    expires_in: int


@dataclass(frozen=True)
class TokenHolder:
    """Who a device's access token speaks for: the device, and when the token was issued, in
    seconds since the epoch."""

    device_id: UUID
    issued: int


@dataclass(frozen=True)
class Opening:
    """A connection the registry lets open: the device, and the registration it is under, in
    its home."""

    device_id: UUID
    home_id: UUID
    registered: datetime


@dataclass(frozen=True)
class Registration:
    """What a device's registration says, once verified: who the device is, its key, and the
    SHA-256 of its jti, if it has one (set-up's The registration; the cloud link 3.17, Held for
    its home)."""

    device_id: UUID
    key: DeviceKey
    jti: bytes | None = None


@dataclass(frozen=True)
class Challenge:
    """A challenge to register a device into a home, issued to one account. The cloud keeps
    its hash, never the challenge itself."""

    home_id: UUID
    account_id: UUID
    create_time: datetime
    expire_time: datetime


@dataclass(frozen=True)
class IssuedChallenge:
    """What the app gets to register a device: the challenge, the address that devices use,
    and the seconds the challenge is valid."""

    challenge: str
    server: str
    expires_in: int


@dataclass(frozen=True)
class Registered:
    """A registration the cloud accepted: the device in the home, and whether it is new
    there, or was there already with this identifier and this key."""

    device: Shown
    new: bool


@dataclass(frozen=True)
class Answer:
    """What a request was answered, as a retry with its Idempotency-Key gets it again: its
    status, and its body."""

    status: int
    body: dict[str, Any]


@dataclass(frozen=True)
class FirstAnswer:
    """The first answer to a request with an Idempotency-Key, and the SHA-256 of what that
    request asked."""

    fingerprint: bytes
    answer: Answer


class Binding(Enum):
    """Where a registration's device stands, against what the cloud holds."""

    # Neither its identifier nor its key is known: it is a new device.
    NEW = "new"
    # It is in the home already, with this identifier and this key: one that lost its state.
    SAME = "same"
    # It is in another home, or its key or its identifier is another device's.
    TAKEN = "taken"


def binding(home_id: UUID, holder: Device | None, key_holder: UUID | None) -> Binding:
    """Where a registration into ``home_id`` stands. ``holder`` is the device the cloud holds
    with the registration's identifier, and ``key_holder`` the identifier of the device that
    holds its key, if the cloud holds either (ai-platform ADR-0012, decision 5)."""
    if holder is None and key_holder is None:
        return Binding.NEW
    if holder is not None and holder.home_id == home_id and key_holder == holder.id:
        return Binding.SAME
    return Binding.TAKEN


def renamed(device: Device, name: str) -> Device:
    """The device with that name, at its next version."""
    return replace(device, name=name, version=device.version + 1)


def named_again(device: Device, name: str | None) -> Device | None:
    """The device that registers again into its home, with the name its registration brought,
    if it had none; ``None`` if it keeps what it has (the app API, Adding a device)."""
    if device.name is not None or name is None:
        return None
    return renamed(device, name)


def identifier(value: object) -> UUID | None:
    """The device identifier that a token's claim holds, compared as a UUID, whatever the
    case of its letters; ``None`` for anything else."""
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        return None
    return UUID(value)


def new_challenge() -> str:
    """A challenge: random bytes, base64url without padding."""
    return secrets.token_urlsafe(CHALLENGE_BYTES)


def challenge_hash(challenge: str) -> bytes:
    """What the cloud keeps of a challenge: its SHA-256."""
    return hashlib.sha256(challenge.encode()).digest()

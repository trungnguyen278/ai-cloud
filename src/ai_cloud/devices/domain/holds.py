# SPDX-License-Identifier: MIT
"""A device held for its home: what the cloud keeps of the registration that bound each device
into its home, and how a device's requests for a token, a set-up by a person of its home and
a confirmation change it (platform/protocols/cloud/README.md, Held for its home, from the cloud
link 3.17; platform/protocols/app/README.md, Confirming a held device, from the app API 1.21;
ai-platform's ADR-0032).

A registration's ``jti`` is kept as its SHA-256, as a challenge is: an assertion's
``registration`` is compared with it, and neither is ever written anywhere as it was (the
cloud link, SEC-5; set-up's The registration).
"""

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Bond:
    """What the cloud keeps of the registration that bound a device into its home."""

    # The SHA-256 of the jti of that registration: None for a binding made before the cloud
    # link 3.17, or by a registration without one, which is never held.
    registration: bytes | None
    # Whether the device has named that registration in an assertion that the cloud accepted.
    named: bool = False
    # Whether the cloud holds the device, which then gets no token.
    held: bool = False
    # What the device's latest held assertion named, as a SHA-256: None if it named none, and
    # while the device is not held.
    held_registration: bytes | None = None


# A binding made before the cloud link 3.17, which has no registration recorded.
UNRECORDED = Bond(None)


def hashed(jti: str) -> bytes:
    """The SHA-256 of a registration's ``jti``, as the cloud keeps and compares it. A JSON
    string may hold a lone surrogate, which UTF-8 cannot encode: it is kept as it came."""
    return hashlib.sha256(jti.encode("utf-8", "surrogatepass")).digest()


def bound(registration: bytes | None) -> Bond:
    """A device that a registration ``registration`` binds into its home, with a ``200`` or a
    ``201`` to a person of that home: it is not held, and has not named it yet."""
    return Bond(registration)


def asked(bond: Bond, named: bytes | None) -> Bond:
    """``bond`` once the device asks for a token with an assertion that names ``named``, and
    passes every other check: the device gets one unless the result is ``held``. Any assertion
    passes for a binding without a registration recorded, and nothing that it names is kept;
    otherwise one that names that registration, and one that names none from a device that has
    never named it. Any other holds the device, and the cloud keeps what it named."""
    if bond.registration is None:
        return bond
    if named == bond.registration:
        return Bond(bond.registration, named=True)
    if named is None and not bond.named:
        return Bond(bond.registration)
    return Bond(bond.registration, bond.named, held=True, held_registration=named)


def confirmed(bond: Bond) -> Bond:
    """``bond`` once a person of the device's home confirms it: the registration that its
    latest held assertion named binds it, and it has named it. For one that named none, the
    registration that bound it stays, and it is taken as a device that has never named it, so
    that an assertion that names none passes as well as one that names it. A device that is not
    held gets nothing from it."""
    if not bond.held:
        return bond
    if bond.held_registration is None:
        return Bond(bond.registration)
    return Bond(bond.held_registration, named=True)

# SPDX-License-Identifier: MIT
"""The service's switch of Drop In, without I/O (ai-platform's ADR-0027, decision 6)."""

# Until an operator first turns it, the switch is off: "the service's switch ... starts off"
# (the app API 1.17, Dropping in), so that a cloud that deploys Drop In offers none until its
# operator chooses to.
STARTS_ON = False


def turned_on(turned: bool | None) -> bool:
    """Whether the switch is on, as an operator turned it last: ``turned``, None if none has."""
    return STARTS_ON if turned is None else turned


def allowed(turned: bool | None, *, served: bool) -> bool:
    """Whether the service allows Drop In: its switch is on, as ``turned`` has it, and its
    deployment names a LiveKit server, ``served``, to carry the sound (the app API's "while
    the service allows it"; docs/decisions/0021-livekit-rooms.md)."""
    return served and turned_on(turned)

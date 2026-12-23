# SPDX-License-Identifier: MIT
"""What Drop In needs from outside: its store."""

from datetime import datetime
from typing import Protocol


class Store(Protocol):
    """Where the switch is kept, which every replica reads."""

    async def switch(self) -> bool | None:
        """Whether the service allows Drop In, as an operator turned it last; None if none
        has."""
        ...

    async def turn(self, on: bool, now: datetime) -> None:
        """Turn the switch on or off, at ``now``."""
        ...

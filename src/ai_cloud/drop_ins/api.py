# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of Drop In.

The api process gives ``DropIns`` to the devices, which read the service's switch at each
decision that it holds: what the app sees of a device's Drop In, and each change of its setting.
``ai-cloud drop-in`` turns the switch, and the admin page's control turns it through the same
``DropIns.turn``; ``ai-cloud migrate`` runs ``MIGRATIONS``.
"""

from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.db.tables import MIGRATIONS
from ai_cloud.drop_ins.service import SwitchService

__all__ = ["MIGRATIONS", "DropIns"]


class DropIns:
    """Drop In, put together for a process."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._switch = SwitchService(PostgresStore(engine))

    async def allowed(self) -> bool:
        """Whether the service allows Drop In now, as every replica reads it: what the devices'
        ``DropInSwitch`` port asks."""
        return await self._switch.allowed()

    async def turn(self, on: bool) -> None:
        """Allow Drop In, or stop allowing it, for every replica at once."""
        await self._switch.turn(on)

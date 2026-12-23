# SPDX-License-Identifier: MIT
"""Drop In's store, in PostgreSQL (docs/decisions/0020-drop-in.md)."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.drop_ins.db.tables import SWITCH, switch


class PostgresStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def switch(self) -> bool | None:
        async with self._engine.connect() as db:
            found = await db.execute(select(switch.c.allowed).where(switch.c.id == SWITCH))
        return found.scalar_one_or_none()

    async def turn(self, on: bool, now: datetime) -> None:
        given = insert(switch).values(id=SWITCH, allowed=on, update_time=now)
        async with self._engine.begin() as db:
            await db.execute(
                given.on_conflict_do_update(
                    index_elements=[switch.c.id],
                    set_={
                        "allowed": given.excluded.allowed,
                        "update_time": given.excluded.update_time,
                    },
                )
            )

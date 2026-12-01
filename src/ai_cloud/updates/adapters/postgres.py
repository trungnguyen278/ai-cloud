# SPDX-License-Identifier: MIT
"""The updates' store, in PostgreSQL (docs/decisions/0014-updates.md)."""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import Text, and_, bindparam, delete, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.updates.db.tables import link_lowests, software_lowests
from ai_cloud.updates.domain.lowests import Lowests, software_version


class PostgresStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def lowests(self, models: Collection[tuple[str, str]] | None) -> Lowests:
        lowest = software_lowests.c
        software = select(lowest.kind, lowest.model, lowest.version)
        if models is not None:
            # Two arrays, however many models a replica's sessions have: IN would take two
            # parameters for each, and asyncpg takes 32,767 at most.
            kinds = bindparam("kinds", [kind for kind, _ in models], type_=ARRAY(Text))
            names = bindparam("models", [model for _, model in models], type_=ARRAY(Text))
            wanted = (
                func.unnest(kinds, names)
                .table_valued("kind", "model")
                .render_derived(name="wanted")  # unnest(...) AS wanted(kind, model)
            )
            software = software.join(
                wanted, and_(lowest.kind == wanted.c.kind, lowest.model == wanted.c.model)
            )
        async with self._engine.connect() as db:
            link = await db.execute(select(link_lowests.c.major, link_lowests.c.minor))
            found = await db.execute(software)
        return Lowests(
            link={row.major: row.minor for row in link},
            # The operator's command keeps only versions that SemVer reads.
            software={(row.kind, row.model): software_version(row.version) for row in found},
        )

    async def set_link(self, major: int, minor: int, now: datetime) -> None:
        given = insert(link_lowests).values(major=major, minor=minor, update_time=now)
        async with self._engine.begin() as db:
            await db.execute(
                given.on_conflict_do_update(
                    index_elements=[link_lowests.c.major],
                    set_={"minor": given.excluded.minor, "update_time": given.excluded.update_time},
                )
            )

    async def clear_link(self, major: int) -> bool:
        async with self._engine.begin() as db:
            cleared = await db.execute(delete(link_lowests).where(link_lowests.c.major == major))
        return cleared.rowcount == 1

    async def set_software(self, kind: str, model: str, version: str, now: datetime) -> None:
        given = insert(software_lowests).values(
            kind=kind, model=model, version=version, update_time=now
        )
        async with self._engine.begin() as db:
            await db.execute(
                given.on_conflict_do_update(
                    index_elements=[software_lowests.c.kind, software_lowests.c.model],
                    set_={
                        "version": given.excluded.version,
                        "update_time": given.excluded.update_time,
                    },
                )
            )

    async def clear_software(self, kind: str, model: str) -> bool:
        async with self._engine.begin() as db:
            cleared = await db.execute(
                delete(software_lowests).where(
                    software_lowests.c.kind == kind, software_lowests.c.model == model
                )
            )
        return cleared.rowcount == 1

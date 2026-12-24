# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of Drop In.

The api process gives ``DropIns`` to the devices, which read the service's switch at each
decision that it holds: what the app sees of a device's Drop In, and each change of its setting;
and which their sessions ask what conversations they hold, and tell how the devices end them.
It serves ``DropIns.router``, the app API's Drop Ins, made once the devices are, since a Drop
In opens through them. ``ai-cloud drop-in`` turns the switch, and the admin page's control turns
it through the same ``DropIns.turn``; ``ai-cloud migrate`` runs ``MIGRATIONS``. The worker runs
``consumers``, which close the room of each Drop In that ends, end those of a person who left
a home and of a session that ended, and forget a deleted home's Drop Ins, and ``sweeps``. Each
takes the LiveKit server's rooms, or None when the deployment names no server: the service then
allows no Drop In, whatever its switch.
"""

from collections.abc import Collection
from uuid import UUID

from fastapi import APIRouter
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.api import Accounts, HomeDeleted, MemberRemoved, SessionEnded
from ai_cloud.devices.api import Devices, Held, Registry
from ai_cloud.drop_ins.adapters.accounts import AccountsPeople
from ai_cloud.drop_ins.adapters.postgres import PostgresStore
from ai_cloud.drop_ins.db.tables import MIGRATIONS, OUTBOX
from ai_cloud.drop_ins.domain.events import DropInEnded
from ai_cloud.drop_ins.ports import Rooms
from ai_cloud.drop_ins.routes import router
from ai_cloud.drop_ins.service import (
    Closings,
    DropInsService,
    Endings,
    Forgetting,
    HeldDropIns,
    Sweeps,
    SwitchService,
)
from ai_cloud.drop_ins.settings import DropInsSettings
from ai_cloud.shared.app_api import AppApiSettings
from ai_cloud.shared.events import Consumer
from ai_cloud.shared.sweeps import Sweep

__all__ = ["MIGRATIONS", "OUTBOX", "DropIns", "DropInsSettings", "consumers", "sweeps"]


class DropIns:
    """Drop In, put together for a process, with the rooms of its LiveKit server: None in a
    process that opens none, or when the deployment names no server."""

    def __init__(self, engine: AsyncEngine, *, rooms: Rooms | None) -> None:
        self._store = PostgresStore(engine)
        self._rooms = rooms
        self._switch = SwitchService(self._store, served=rooms is not None)
        self._held = HeldDropIns(self._store)

    async def allowed(self) -> bool:
        """Whether the service allows Drop In now, as every replica reads it: what the devices'
        ``DropInSwitch`` port asks."""
        return await self._switch.allowed()

    async def on(self) -> bool:
        """Whether the service's switch is on, as an operator turned it last."""
        return await self._switch.on()

    async def turn(self, on: bool) -> None:
        """Allow Drop In, or stop allowing it, for every replica at once: turning it off ends
        every Drop In."""
        await self._switch.turn(on)

    # The devices' Conversations port.

    async def current(self, device_id: UUID) -> Held | None:
        return await self._held.current(device_id)

    async def held(self, conversations: Collection[UUID]) -> dict[UUID, str | None]:
        return await self._held.held(conversations)

    async def ended(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        await self._held.ended(device_id, conversation, reason)

    async def end(self, device_id: UUID, conversation: UUID, reason: str) -> None:
        await self._held.end(device_id, conversation, reason)

    def router(
        self,
        settings: DropInsSettings,
        app_api: AppApiSettings,
        *,
        answer_timeout: float,
        accounts: Accounts,
        devices: Devices,
    ) -> APIRouter:
        """The app API's Drop Ins, which open through ``devices`` in the rooms, and wait for a
        device at most ``answer_timeout``, the devices' ``device_answer_timeout``."""
        service = DropInsService(
            settings=settings,
            app_api=app_api,
            answer_timeout=answer_timeout,
            store=self._store,
            people=AccountsPeople(accounts),
            devices=devices,
            rooms=self._rooms,
        )
        return router(service)


def consumers(engine: AsyncEngine, redis: Redis, rooms: Rooms | None) -> list[Consumer]:
    """What Drop In does with events, in the worker: each Drop In that ends has its device's
    session checked, and its room closed; those of a person who left a home, and of a session
    of an app that ended, end; a deleted home's Drop Ins go, as PRIV-4 says."""
    closings = Closings(rooms, Registry(engine, redis))
    endings = Endings(PostgresStore(engine))
    forgetting = Forgetting(PostgresStore(engine))
    return [
        Consumer("drop_ins.room_closings", {DropInEnded.TYPE: closings.drop_in_ended}),
        Consumer("drop_ins.member_removals", {MemberRemoved.TYPE: endings.member_removed}),
        Consumer("drop_ins.session_ends", {SessionEnded.TYPE: endings.session_ended}),
        Consumer("drop_ins.home_deletions", {HomeDeleted.TYPE: forgetting.home_deleted}),
    ]


def sweeps(
    settings: DropInsSettings, engine: AsyncEngine, redis: Redis, rooms: Rooms | None
) -> list[Sweep]:
    """What the worker sweeps of Drop In's data: the Drop Ins that no request waits for any
    more, those that ended before their device joined once past their time, those that
    nothing holds any more, and the records past drop_in_retention."""
    sweeping = Sweeps(settings, PostgresStore(engine), Registry(engine, redis), rooms)
    every = settings.sweeps
    return [
        Sweep("drop_ins.abandoned", every.abandoned, sweeping.abandoned),
        Sweep("drop_ins.unstarted", every.unstarted, sweeping.unstarted),
        Sweep("drop_ins.orphans", every.orphans, sweeping.orphans),
        Sweep("drop_ins.records", every.records, sweeping.records),
    ]

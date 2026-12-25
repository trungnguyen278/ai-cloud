# SPDX-License-Identifier: MIT
"""The service's switch of Drop In, which the devices read at each decision that it holds, and
which an operator turns while the cloud runs, with ``ai-cloud drop-in`` and the admin page's
control alike (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md). It is read
from the store each time, and never kept past one decision, so that every replica follows a
turn at once. Turning it off ends each Drop In, not_allowed, in the same transaction: their
events close the rooms, and have the devices' sessions send the end, wherever a replica holds
each (the app API 1.17, Dropping in)."""

import logging
from datetime import UTC, datetime

from ai_cloud.devices.api import EndReason
from ai_cloud.drop_ins.domain.switch import allowed, turned_on
from ai_cloud.drop_ins.ports import Store

log = logging.getLogger(__name__)


class SwitchService:
    def __init__(self, store: Store, *, served: bool) -> None:
        """``served`` says whether the deployment names a LiveKit server."""
        self._store = store
        self._served = served

    async def allowed(self) -> bool:
        """Whether the service allows Drop In now."""
        async with self._store.transaction() as store:
            return allowed(await store.switch(lock=False), served=self._served)

    async def on(self) -> bool:
        """Whether the switch is on, whatever the server."""
        async with self._store.transaction() as store:
            return turned_on(await store.switch(lock=False))

    async def turn(self, on: bool) -> None:
        """Allow Drop In, or stop allowing it, which ends every Drop In."""
        moment = datetime.now(UTC)
        async with self._store.transaction() as store:
            await store.turn(on, moment)
            ended = 0 if on else await store.end_all(EndReason.NOT_ALLOWED, moment)
        log.info("the service's switch of Drop In was turned", extra={"on": on, "ended": ended})

# SPDX-License-Identifier: MIT
"""The service's switch of Drop In, which the devices read at each decision that it holds, and
which an operator turns while the cloud runs, with ``ai-cloud drop-in`` and the admin page's
control alike (ai-platform's ADR-0027, decision 6; docs/decisions/0020-drop-in.md). It is read
from the store each time, and never kept past one decision, so that every replica follows a
turn at once."""

import logging
from datetime import UTC, datetime

from ai_cloud.drop_ins.domain.switch import STARTS_ON
from ai_cloud.drop_ins.ports import Store

log = logging.getLogger(__name__)


class SwitchService:
    def __init__(self, store: Store) -> None:
        self._store = store

    async def allowed(self) -> bool:
        """Whether the service allows Drop In now."""
        turned = await self._store.switch()
        return STARTS_ON if turned is None else turned

    async def turn(self, on: bool) -> None:
        """Allow Drop In, or stop allowing it."""
        await self._store.turn(on, datetime.now(UTC))
        log.info("the service's switch of Drop In was turned", extra={"on": on})

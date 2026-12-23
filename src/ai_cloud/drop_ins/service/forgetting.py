# SPDX-License-Identifier: MIT
"""What Drop In forgets when the accounts say that a home is gone: its Drop Ins, each record
and each under way, which "all go with the home" (the app API 1.17, Dropping in; PRIV-4;
docs/decisions/0009-domain-events.md)."""

import logging

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.drop_ins.ports import Store
from ai_cloud.shared.events import Event

log = logging.getLogger(__name__)


class Forgetting:
    """The consumer of the accounts' deletions. Its handler is idempotent: forgetting what is
    gone does nothing."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def home_deleted(self, event: Event) -> None:
        """A deleted home's Drop Ins go. Each under way, or waiting for its device, goes with
        an end's event, which closes its room and has its device's session send the cloud's
        end, and a request that waits for it answers 404, as the home is gone
        (docs/decisions/0021-livekit-rooms.md, decision 11)."""
        home_id = HomeDeleted.from_data(event.data).home_id
        async with self._store.transaction() as store:
            ended, forgotten = await store.forget_home(home_id)
        if forgotten:
            log.info(
                "a deleted home's Drop Ins are forgotten",
                extra={"home": str(home_id), "drop_ins": forgotten, "ended": ended},
            )

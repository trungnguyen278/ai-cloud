# SPDX-License-Identifier: MIT
"""What the conversation module forgets when the accounts say that a home is gone, or the
devices that a device left its home: their conversations, which go with them (PRIV-4; the cloud
link, leave; docs/decisions/0009-domain-events.md, docs/decisions/0031-conversations.md)."""

import logging

from ai_cloud.accounts.api import HomeDeleted
from ai_cloud.conversation.ports import Store
from ai_cloud.devices.api import DeviceRemoved
from ai_cloud.shared.events import Event

log = logging.getLogger(__name__)


class Forgetting:
    """The consumer of the accounts' deletions and of the devices' removals. Its handlers are
    idempotent: forgetting what is gone does nothing."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def home_deleted(self, event: Event) -> None:
        """A deleted home's conversations go. Each under way goes with an end's event, which
        closes its room and has its device's session send the cloud's end."""
        home_id = HomeDeleted.from_data(event.data).home_id
        async with self._store.transaction() as store:
            ended, forgotten = await store.forget_home(home_id)
        if forgotten:
            log.info(
                "a deleted home's conversations are forgotten",
                extra={"home": str(home_id), "conversations": forgotten, "ended": ended},
            )

    async def device_removed(self, event: Event) -> None:
        """A removed device's conversations go, those of the registration that it left with:
        not those of one that came since. Each under way goes with an end's event, as above."""
        removed = DeviceRemoved.from_data(event.data)
        async with self._store.transaction() as store:
            ended, forgotten = await store.forget_registration(
                removed.device_id, removed.registered
            )
        if forgotten:
            log.info(
                "a removed device's conversations are forgotten",
                extra={
                    "device": str(removed.device_id),
                    "conversations": forgotten,
                    "ended": ended,
                },
            )

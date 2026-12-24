# SPDX-License-Identifier: MIT
"""What Drop In ends when the accounts say that what allowed one went: a Drop In "lasts until
... the person leaves the home, is removed from it, or the session of their app ends", and so
does one that waits for its device (the app API 1.17, Dropping in;
docs/decisions/0009-domain-events.md; docs/decisions/0022-drop-in-records.md, decision 1).

Each ends ``not_allowed``, as the cloud link's reasons say of the person's place in the home
and the session of their app. Its record stays, with the person's name then, since the records
belong to the home: "they stay when the person leaves the home or is removed from it".
"""

import logging
from datetime import UTC, datetime

from ai_cloud.accounts.api import MemberRemoved, SessionEnded
from ai_cloud.devices.api import EndReason
from ai_cloud.drop_ins.ports import Store
from ai_cloud.shared.events import Event

log = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(UTC)


class Endings:
    """The consumer of the accounts' removals and sessions' ends. Its handlers are idempotent:
    a Drop In that has ended ends no more. Each end writes its event, which closes the room
    and has the device's session send the cloud's end; a request that waits for one answers
    as the cloud would answer it then, 404 or 401."""

    def __init__(self, store: Store) -> None:
        self._store = store

    async def member_removed(self, event: Event) -> None:
        """The Drop Ins of a person who left the home, or was removed from it, end: their
        account deleted, too, which removes them from each home it does not own."""
        removed = MemberRemoved.from_data(event.data)
        async with self._store.transaction() as store:
            ended = await store.end_member(
                removed.home_id, removed.member_id, EndReason.NOT_ALLOWED, now()
            )
        if ended:
            log.info(
                "the Drop Ins of a person who left a home ended",
                extra={"home": str(removed.home_id), "drop_ins": ended},
            )

    async def session_ended(self, event: Event) -> None:
        """The Drop Ins that a session of an app asked for end with it."""
        session_id = SessionEnded.from_data(event.data).session_id
        async with self._store.transaction() as store:
            ended = await store.end_session(session_id, EndReason.NOT_ALLOWED, now())
        if ended:
            log.info(
                "the Drop Ins of a session that ended ended",
                extra={"session": str(session_id), "drop_ins": ended},
            )

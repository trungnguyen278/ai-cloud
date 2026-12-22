# SPDX-License-Identifier: MIT
"""What the worker sweeps of the accounts' data once it is past its time
(docs/decisions/0016-sweeps.md): what a request would no longer use, which the requests forget on
their way only for their own account or home."""

from datetime import timedelta

from ai_cloud.accounts.ports import Store
from ai_cloud.accounts.service.common import now
from ai_cloud.accounts.settings import AccountsSettings
from ai_cloud.shared.app_api import AppApiSettings


class Sweeps:
    """Each sweep removes at most ``limit`` rows in one transaction, and says how many."""

    def __init__(self, store: Store, settings: AccountsSettings, app_api: AppApiSettings) -> None:
        self._store = store
        self._idle = timedelta(seconds=settings.refresh_idle)
        self._retention = timedelta(seconds=app_api.idempotency_retention)

    async def idle_sessions(self, limit: int) -> int:
        """End the sessions left unused for refresh_idle (the app API's Sessions), as the
        next sign-in to their account would."""
        async with self._store.transaction() as store:
            return await store.sweep_idle_sessions(unused_since=now() - self._idle, limit=limit)

    async def expired_invitations(self, limit: int) -> int:
        """Forget the invitations past their time, used or not, whose codes join nobody."""
        async with self._store.transaction() as store:
            return await store.sweep_expired_invitations(now=now(), limit=limit)

    async def first_answers(self, limit: int) -> int:
        """Forget the first answers older than idempotency_retention, which no retry gets."""
        async with self._store.transaction() as store:
            return await store.sweep_first_answers(before=now() - self._retention, limit=limit)

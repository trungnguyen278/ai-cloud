# SPDX-License-Identifier: MIT
"""What the worker sweeps of the devices' data once it is past its time
(docs/decisions/0016-sweeps.md): what a request would no longer use."""

from datetime import timedelta

from ai_cloud.devices.ports import Store
from ai_cloud.devices.service.devices import now
from ai_cloud.shared.app_api import AppApiSettings


class Sweeps:
    """Each sweep removes at most ``limit`` rows in one transaction, and says how many."""

    def __init__(self, store: Store, app_api: AppApiSettings) -> None:
        self._store = store
        self._retention = timedelta(seconds=app_api.idempotency_retention)

    async def expired_challenges(self, limit: int) -> int:
        """Forget the challenges past their time, which no registration may use."""
        async with self._store.transaction() as store:
            return await store.sweep_expired_challenges(now=now(), limit=limit)

    async def first_answers(self, limit: int) -> int:
        """Forget the first answers older than idempotency_retention, which no retry gets."""
        async with self._store.transaction() as store:
            return await store.sweep_first_answers(before=now() - self._retention, limit=limit)

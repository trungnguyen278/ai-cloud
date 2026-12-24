# SPDX-License-Identifier: MIT
"""What the accounts know of people, through their api (docs/architecture.md, How modules
talk)."""

from uuid import UUID

from ai_cloud.accounts.api import Accounts, Role
from ai_cloud.accounts.api import Unauthenticated as AccountUnauthenticated
from ai_cloud.drop_ins.domain.errors import Unauthenticated
from ai_cloud.drop_ins.domain.model import Person, Principal


class AccountsPeople:
    def __init__(self, accounts: Accounts) -> None:
        self._accounts = accounts

    async def principal(self, access_token: str) -> Principal:
        try:
            principal = await self._accounts.authenticate(access_token)
        except AccountUnauthenticated as error:
            raise Unauthenticated(str(error)) from None
        return Principal(principal.account_id, principal.session_id)

    async def person(self, account_id: UUID, home_id: UUID) -> Person | None:
        membership = await self._accounts.membership(account_id, home_id)
        if membership is None:
            return None
        # The owner alone reads and ends every Drop In of the home, and deletes their records
        # (the app API 1.18, Dropping in).
        return Person(
            membership.member_id, membership.display_name, owns=membership.role is Role.OWNER
        )

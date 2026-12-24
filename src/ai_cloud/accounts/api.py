# SPDX-License-Identifier: MIT
"""What the entry points and the other modules may use of the accounts.

The api process serves ``Accounts.router``; the other modules learn whom a request
speaks for from ``Accounts.authenticate``, and what that account is in a home from
``Accounts.membership``; ``ai-cloud migrate`` runs ``MIGRATIONS``.

The other modules learn what happened from the accounts' events: ``MemberRemoved``,
``HomeDeleted``, ``AccountDeleted`` and ``SessionEnded``, each with its ``TYPE`` and its
``from_data``. The worker relays them from ``OUTBOX``, and runs ``sweeps``, which remove what
is past its time.
"""

from uuid import UUID

import httpx2
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from ai_cloud.accounts.adapters.development import DevelopmentProvider
from ai_cloud.accounts.adapters.google import google
from ai_cloud.accounts.adapters.oidc import IdTokenProviders, OidcProvider
from ai_cloud.accounts.adapters.postgres import PostgresStore
from ai_cloud.accounts.adapters.redis import RedisNonces
from ai_cloud.accounts.db.tables import MIGRATIONS, OUTBOX
from ai_cloud.accounts.domain.errors import Unauthenticated
from ai_cloud.accounts.domain.events import (
    AccountDeleted,
    HomeDeleted,
    MemberRemoved,
    SessionEnded,
)
from ai_cloud.accounts.domain.model import Membership, Principal, Role
from ai_cloud.accounts.routes import router
from ai_cloud.accounts.service import AccountsService, HomesService, SignIns, Sweeps
from ai_cloud.accounts.settings import AccountsSettings
from ai_cloud.shared.app_api import AppApiSettings
from ai_cloud.shared.catalog import Catalogs
from ai_cloud.shared.jose import SigningKeys, TokenSettings
from ai_cloud.shared.rates import RedisRateLimiter
from ai_cloud.shared.sweeps import Sweep

__all__ = [
    "MIGRATIONS",
    "OUTBOX",
    "AccountDeleted",
    "Accounts",
    "AccountsSettings",
    "HomeDeleted",
    "MemberRemoved",
    "Membership",
    "Principal",
    "Role",
    "SessionEnded",
    "Unauthenticated",
    "sweeps",
]

NONCE_RATE_PREFIX = "accounts:nonce-rate:"
INVITATION_RATE_PREFIX = "accounts:invitation-rate:"


class Accounts:
    """The accounts module, put together for a process."""

    def __init__(
        self,
        settings: AccountsSettings,
        tokens: TokenSettings,
        app_api: AppApiSettings,
        *,
        catalogs: Catalogs,
        keys: SigningKeys,
        engine: AsyncEngine,
        redis: Redis,
        http: httpx2.AsyncClient,
    ) -> None:
        providers: list[OidcProvider] = []
        if settings.google.client_ids:
            providers.append(google(http, settings.google.client_ids, settings.jwks, tokens.leeway))
        development = (
            DevelopmentProvider(settings.development, tokens.leeway)
            if settings.development.enabled
            else None
        )
        if development is not None:
            providers.append(development.verifier)
        self.development = development is not None
        store = PostgresStore(engine)
        nonces = RedisNonces(redis)
        sign_ins = SignIns(
            nonces=nonces,
            id_tokens=IdTokenProviders(providers),
            recent_sign_in=settings.recent_sign_in,
        )
        self._service = AccountsService(
            settings=settings,
            tokens=tokens,
            keys=keys,
            store=store,
            nonces=nonces,
            nonce_rate=RedisRateLimiter(redis, NONCE_RATE_PREFIX, settings.nonce_rate),
            sign_ins=sign_ins,
            development=development,
            catalogs=catalogs,
        )
        self._homes = HomesService(
            settings=settings,
            app_api=app_api,
            store=store,
            sign_ins=sign_ins,
            invitation_rate=RedisRateLimiter(
                redis, INVITATION_RATE_PREFIX, settings.invitation_rate
            ),
        )
        self.router = router(
            self._service, self._homes, settings.join, catalogs, development=self.development
        )

    async def authenticate(self, access_token: str) -> Principal:
        """The account and session ``access_token`` speaks for; ``Unauthenticated`` if
        it does not verify, or its session has ended."""
        return await self._service.authenticate(access_token)

    async def membership(self, account_id: UUID, home_id: UUID) -> Membership | None:
        """The account's person in the home: their role, whether they manage the home, and
        the home's name for them. ``None`` if the account is not in it, or the home does not
        exist: the other modules then answer as if it did not exist (SEC-6)."""
        return await self._homes.membership(account_id, home_id)


def sweeps(settings: AccountsSettings, app_api: AppApiSettings, engine: AsyncEngine) -> list[Sweep]:
    """What the worker sweeps of the accounts' data: the sessions left unused, the invitations
    past their time, and the first answers that no retry gets any more."""
    sweeping = Sweeps(PostgresStore(engine), settings, app_api)
    every = settings.sweeps
    return [
        Sweep("accounts.idle_sessions", every.idle_sessions, sweeping.idle_sessions),
        Sweep(
            "accounts.expired_invitations", every.expired_invitations, sweeping.expired_invitations
        ),
        Sweep("accounts.first_answers", every.first_answers, sweeping.first_answers),
    ]

# SPDX-License-Identifier: MIT
"""The app API's signing in, sessions, and the account (platform/protocols/app/README.md)."""

import logging
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ai_cloud.accounts.domain import errors
from ai_cloud.accounts.domain.model import (
    Account,
    AccountChanges,
    Identity,
    Session,
    Tokens,
)
from ai_cloud.accounts.routes.http import call
from ai_cloud.accounts.service import AccountsService
from ai_cloud.shared import oauth
from ai_cloud.shared.app_api import (
    API,
    NO_STORE,
    PROTOCOL,
    condition,
    instant,
    item_id,
    json_body,
    kept_name,
    page_request,
)
from ai_cloud.shared.oauth import OAuthError
from ai_cloud.shared.protocols import Schema, protocol_schema
from ai_cloud.shared.redis import UNREACHABLE, UNREACHABLE_DETAIL

# Fixed by the app API (platform/protocols/app/README.md, and schema.json).
TOKEN_PATH = "/app/token"
REVOKE_PATH = "/app/revoke"
TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"  # RFC 8693, 2.1
REFRESH = "refresh_token"  # RFC 6749, 6
ISSUED_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"  # RFC 8693, 3

log = logging.getLogger(__name__)


def account_routes(service: AccountsService, Authenticated: Any, *, development: bool) -> APIRouter:
    """The routes of signing in, sessions and the account; the development provider's too,
    if ``development``. ``Authenticated`` annotates who a request speaks for."""
    schemas = {
        name: protocol_schema(PROTOCOL, name)
        for name in (
            "token_exchange_request",
            "refresh_request",
            "revoke_request",
            "account_update",
            "id_token_request",
            "identity_link_request",
            "development_id_token_request",
        )
    }
    routes = APIRouter()

    # Signing in.

    @routes.post(f"{API}/nonces")
    async def issue_nonce(request: Request) -> Response:
        address = request.client.host if request.client is not None else ""
        nonce, lifetime = await call(service.issue_nonce(address))
        return JSONResponse({"nonce": nonce, "expires_in": lifetime}, 201, headers=NO_STORE)

    @routes.post(TOKEN_PATH)
    async def token(request: Request) -> Response:
        try:
            form = await oauth.form(request)
            grant = form.get("grant_type")
            if grant == TOKEN_EXCHANGE:
                _check_form(schemas["token_exchange_request"], form)
                label = kept_name(form, "session_label")
                tokens = await service.exchange(form["subject_token"], form["client_id"], label)
                return _tokens(tokens, exchanged=True)
            if grant == REFRESH:
                _check_form(schemas["refresh_request"], form)
                tokens = await service.refresh(form["refresh_token"], form["client_id"])
                return _tokens(tokens, exchanged=False)
            if grant is None:
                raise OAuthError("invalid_request", "grant_type is missing")
            raise OAuthError("unsupported_grant_type", "this version has no such grant")
        except OAuthError as error:
            return error.response()
        except errors.InvalidClient as error:
            return OAuthError("invalid_client", str(error), 401).response()
        except errors.InvalidGrant as error:
            log.info("a token request was refused", extra={"reason": str(error)})
            return OAuthError("invalid_grant", str(error)).response()
        except errors.ProviderUnavailable as error:
            log.warning("a provider is unavailable", extra={"reason": str(error)})
            return OAuthError("temporarily_unavailable", str(error), 503).response()
        except UNREACHABLE:
            # Redis away, at the nonces' store: as the devices' token endpoint answers it, and
            # not logged, as the api's listeners warn of it (docs/decisions/0027-rates-without-
            # redis.md).
            return OAuthError("temporarily_unavailable", UNREACHABLE_DETAIL, 503).response()

    @routes.post(REVOKE_PATH)
    async def revoke(request: Request) -> Response:
        try:
            form = await oauth.form(request)
            _check_form(schemas["revoke_request"], form)
            await service.revoke(form["token"], form.get("token_type_hint"), form["client_id"])
        except OAuthError as error:
            return error.response()
        except errors.InvalidClient as error:
            return OAuthError("invalid_client", str(error), 401).response()
        return Response(status_code=200, headers=NO_STORE)

    # The account.

    @routes.get(f"{API}/account")
    async def read_account(principal: Authenticated) -> Response:
        return _account(await call(service.account(principal)))

    @routes.patch(f"{API}/account")
    async def change_account(request: Request, principal: Authenticated) -> Response:
        body = await json_body(request, schemas["account_update"])
        languages = body.get("languages")
        changes = AccountChanges(
            kept_name(body, "display_name"), None if languages is None else tuple(languages)
        )
        return _account(
            await call(service.update_account(principal, changes, condition(request, body)))
        )

    @routes.post(f"{API}/account:delete")
    async def delete_account(request: Request, principal: Authenticated) -> Response:
        body = await json_body(request, schemas["id_token_request"])
        await call(service.delete_account(principal, body["id_token"]))
        return Response(status_code=204)

    # Identities.

    @routes.post(f"{API}/account/identities")
    async def link_identity(request: Request, principal: Authenticated) -> Response:
        # Apple's authorization_code may come too: the cloud signs in with no Apple yet.
        body = await json_body(request, schemas["identity_link_request"])
        linking = service.link_identity(principal, body["id_token"], body["account_id_token"])
        return JSONResponse(_identity(await call(linking)), 201, headers=NO_STORE)

    # A custom method, as deleting the account is, since a DELETE carries no body.
    @routes.post(API + "/account/identities/{identity_id}:delete")
    async def remove_identity(
        identity_id: str, request: Request, principal: Authenticated
    ) -> Response:
        body = await json_body(request, schemas["id_token_request"])
        await call(service.remove_identity(principal, item_id(identity_id), body["id_token"]))
        return Response(status_code=204)

    # Sessions.

    @routes.get(f"{API}/account/sessions")
    async def list_sessions(request: Request, principal: Authenticated) -> Response:
        page_size, after = page_request(request)
        page = await call(service.sessions(principal, page_size, after))
        body = {
            "sessions": [_session(s, current=s.id == principal.session_id) for s in page.items],
            "next_page_token": page.next_page_token,
        }
        return JSONResponse(body, headers=NO_STORE)

    @routes.delete(API + "/account/sessions/{session_id}")
    async def end_session(session_id: str, principal: Authenticated) -> Response:
        await call(service.end_session(principal, item_id(session_id)))
        return Response(status_code=204)

    @routes.post(f"{API}/account/sessions:deleteOthers")
    async def end_other_sessions(principal: Authenticated) -> Response:
        await call(service.end_other_sessions(principal))
        return Response(status_code=204)

    # Development: absent elsewhere, so that it answers 404 (the app API, Development).

    if development:

        @routes.post(f"{API}/development/id-tokens")
        async def development_id_token(request: Request) -> Response:
            # It takes a name as a provider gives one, which the sign-in then cleans.
            body = await json_body(request, schemas["development_id_token_request"])
            id_token = service.development_id_token(
                body["nonce"], body["display_name"], body.get("email")
            )
            return JSONResponse({"id_token": id_token}, 201, headers=NO_STORE)

    return routes


def _check_form(schema: Schema, form: dict[str, str]) -> None:
    if (problem := schema.problem(form)) is not None:
        raise OAuthError("invalid_request", problem)


def _tokens(tokens: Tokens, *, exchanged: bool) -> Response:
    body: dict[str, Any] = {
        "access_token": tokens.access_token,
        "token_type": "Bearer",
        "expires_in": tokens.expires_in,
        "refresh_token": tokens.refresh_token,
    }
    if exchanged:
        body["issued_token_type"] = ISSUED_ACCESS_TOKEN
    return JSONResponse(body, headers=NO_STORE)


def _account(account: Account) -> Response:
    body: dict[str, Any] = {
        "id": str(account.id),
        "display_name": account.display_name,
        "languages": list(account.languages),
        "identities": [_identity(identity) for identity in account.identities],
        "create_time": instant(account.create_time),
        "etag": account.etag,
    }
    if account.email is not None:
        body["email"] = account.email
    # The etag is in the body only, which validates no stored answer (the app API 1.10,
    # Requests).
    return JSONResponse(body, headers=NO_STORE)


def _identity(identity: Identity) -> dict[str, Any]:
    body = {
        "id": str(identity.id),
        "provider": identity.provider,
        "create_time": instant(identity.create_time),
    }
    if identity.email is not None:
        body["email"] = identity.email
    return body


def _session(session: Session, *, current: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": str(session.id),
        "create_time": instant(session.create_time),
        "last_use_time": instant(session.last_use_time),
        "current": current,
    }
    if session.label is not None:
        body["label"] = session.label
    return body

# SPDX-License-Identifier: MIT
"""The devices' endpoints: the app API's devices (platform/protocols/app/README.md,
Devices), their updates, their Drop In's setting and opening their set-up included, and the
cloud link's token endpoint and control channel (platform/protocols/cloud/README.md,
Connecting).

Each body is read and checked here (SEC-14); the services do the rest. A registration's
answer is kept as the routes make it, so that a retry gets the same, a refusal included. The
token endpoint answers errors as OAuth does (RFC 6749, 5.2); the control channel's handshake
as Problem Details, whose status the device acts on.
"""

import logging
from collections.abc import Awaitable
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, WebSocket
from fastapi.responses import JSONResponse

from ai_cloud.devices.adapters.websocket import WebSocketChannel
from ai_cloud.devices.domain import errors, link
from ai_cloud.devices.domain.assertion import ASSERTION_TYPE, GRANT_TYPE, TOKEN_PATH
from ai_cloud.devices.domain.model import ACTIONS, Answer, Registered, Shown
from ai_cloud.devices.domain.requests import CANCEL, CONFIGURE, INSTALL, DeviceRequest
from ai_cloud.devices.service import DevicesService, DeviceTokens, Links, Outcome
from ai_cloud.shared.app_api import (
    API,
    NO_STORE,
    PROTOCOL,
    StatusProblems,
    TypedProblems,
    bearer_token,
    condition,
    idempotency_key,
    instant,
    item_id,
    json_body,
    kept_name,
    over_the_rate,
    page_request,
    problem_of,
    retry_after_header,
)
from ai_cloud.shared.names import trimmed
from ai_cloud.shared.oauth import CHALLENGE, OAuthError, bearer, form
from ai_cloud.shared.problems import MEDIA_TYPE, Problem
from ai_cloud.shared.protocols import protocol_schema
from ai_cloud.shared.rates import RatesUnavailable
from ai_cloud.shared.redis import UNREACHABLE, UNREACHABLE_DETAIL

log = logging.getLogger(__name__)

# The problems the app acts on (the app API, Errors), with their titles.
_TYPED: TypedProblems = {
    errors.RegistrationInvalid: ("registration_invalid", 400, "Registration invalid"),
    errors.DeviceTaken: ("device_taken", 409, "Device taken"),
    errors.DeviceLimitReached: ("device_limit_reached", 409, "Device limit reached"),
    errors.EtagMismatch: ("etag_mismatch", 409, "Etag mismatch"),
    errors.DeviceNotConnected: ("device_not_connected", 409, "Device not connected"),
    errors.DeviceUnsupported: ("device_unsupported", 409, "Device unsupported"),
    errors.UpdateUnavailable: ("update_unavailable", 409, "Update unavailable"),
    errors.UpdateInProgress: ("update_in_progress", 409, "Update in progress"),
    errors.UnknownChannel: ("unknown_channel", 409, "Unknown channel"),
    errors.DropInUnavailable: ("drop_in_unavailable", 409, "Drop In unavailable"),
}
# Any other problem is about:blank.
_STATUSES: StatusProblems = {
    errors.Unauthenticated: 401,
    errors.NotFound: 404,
    errors.IdempotencyKeyBusy: 409,
    errors.PreconditionFailed: 412,
    errors.IdempotencyKeyReused: 422,
    # A device's answer that the app API does not name: a bad answer from upstream (RFC 9110,
    # 15.6.3); and none in time (the app API 1.11, Updating a device).
    errors.DeviceFailed: 502,
    errors.DeviceTimedOut: 504,
}


def router(service: DevicesService, tokens: DeviceTokens, links: Links) -> APIRouter:
    """The devices' routes."""
    registration_schema = protocol_schema(PROTOCOL, "device_registration")
    update_schema = protocol_schema(PROTOCOL, "device_update")
    version_schema = protocol_schema(PROTOCOL, "update_version_request")
    configure_schema = protocol_schema(PROTOCOL, "update_configure_request")
    drop_in_schema = protocol_schema(PROTOCOL, "drop_in_configure_request")

    async def account(request: Request) -> UUID:
        return await call(service.authenticate(bearer_token(request)))

    Account = Annotated[UUID, Depends(account)]
    routes = APIRouter()

    @routes.post(API + "/homes/{home_id}/device-challenges")
    async def issue_challenge(home_id: str, account: Account) -> Response:
        issued = await call(service.issue_challenge(account, item_id(home_id)))
        body = {
            "challenge": issued.challenge,
            "server": issued.server,
            "expires_in": issued.expires_in,
        }
        return JSONResponse(body, 201, headers=NO_STORE)

    @routes.post(API + "/homes/{home_id}/devices")
    async def register(home_id: str, request: Request, account: Account) -> Response:
        body = await json_body(request, registration_schema)
        key = await idempotency_key(request)
        given = await call(
            service.register(
                account,
                item_id(home_id),
                body["registration"],
                kept_name(body, "name"),
                key,
                _answer,
            )
        )
        return _response(given)

    @routes.get(API + "/homes/{home_id}/devices")
    async def list_devices(home_id: str, request: Request, account: Account) -> Response:
        page_size, after = page_request(request)
        page = await call(service.devices(account, item_id(home_id), page_size, after))
        body = {
            "devices": [_device(device) for device in page.items],
            "next_page_token": page.next_page_token,
        }
        return JSONResponse(body, headers=NO_STORE)

    @routes.get(API + "/homes/{home_id}/devices/{device_id}")
    async def read_device(home_id: str, device_id: str, account: Account) -> Response:
        device = await call(service.device(account, item_id(home_id), item_id(device_id)))
        return JSONResponse(_device(device), headers=NO_STORE)

    @routes.patch(API + "/homes/{home_id}/devices/{device_id}")
    async def rename_device(
        home_id: str, device_id: str, request: Request, account: Account
    ) -> Response:
        body = await json_body(request, update_schema)
        device = await call(
            service.rename(
                account,
                item_id(home_id),
                item_id(device_id),
                trimmed(body["name"]),
                condition(request, body),
            )
        )
        return JSONResponse(_device(device), headers=NO_STORE)

    @routes.delete(API + "/homes/{home_id}/devices/{device_id}")
    async def remove_device(home_id: str, device_id: str, account: Account) -> Response:
        await call(service.remove(account, item_id(home_id), item_id(device_id)))
        return Response(status_code=204)

    # Updating a device (the app API 1.11), which the device answers through its control
    # channel: no Idempotency-Key, for each request is idempotent.

    async def ask(home_id: str, device_id: str, account: UUID, request: DeviceRequest) -> Response:
        device = await call(
            service.ask_update(account, item_id(home_id), item_id(device_id), request)
        )
        return JSONResponse(_device(device), headers=NO_STORE)

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:installUpdate")
    async def install_update(
        home_id: str, device_id: str, request: Request, account: Account
    ) -> Response:
        body = await json_body(request, version_schema)
        return await ask(home_id, device_id, account, DeviceRequest(INSTALL, body["version"]))

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:cancelUpdate")
    async def cancel_update(
        home_id: str, device_id: str, request: Request, account: Account
    ) -> Response:
        body = await json_body(request, version_schema)
        return await ask(home_id, device_id, account, DeviceRequest(CANCEL, body["version"]))

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:configureUpdates")
    async def configure_updates(
        home_id: str, device_id: str, request: Request, account: Account
    ) -> Response:
        body = await json_body(request, configure_schema)
        asked = DeviceRequest(
            CONFIGURE, automatic=body.get("automatic"), channel=body.get("channel")
        )
        return await ask(home_id, device_id, account, asked)

    # A device's Drop In setting (the app API 1.17, Dropping in), which the cloud relays as an
    # update request.

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:configureDropIn")
    async def configure_drop_in(
        home_id: str, device_id: str, request: Request, account: Account
    ) -> Response:
        body = await json_body(request, drop_in_schema)
        device = await call(
            service.configure_drop_in(account, item_id(home_id), item_id(device_id), body["on"])
        )
        return JSONResponse(_device(device), headers=NO_STORE)

    # Opening a device's set-up (the app API 1.19, Opening set-up), which the cloud relays as
    # an update request: no body, and no Idempotency-Key, for it is idempotent.

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:openSetup")
    async def open_setup(home_id: str, device_id: str, account: Account) -> Response:
        device = await call(service.open_setup(account, item_id(home_id), item_id(device_id)))
        return JSONResponse(_device(device), headers=NO_STORE)

    # Confirming a device that the cloud holds for its home (the app API 1.21, Confirming a
    # held device): no body, and no Idempotency-Key, for it is idempotent.

    @routes.post(API + "/homes/{home_id}/devices/{device_id}:confirm")
    async def confirm(home_id: str, device_id: str, account: Account) -> Response:
        device = await call(service.confirm(account, item_id(home_id), item_id(device_id)))
        return JSONResponse(_device(device), headers=NO_STORE)

    # The cloud link's token endpoint, which devices reach without the app API's version.

    @routes.post(TOKEN_PATH)
    async def device_token(request: Request) -> Response:
        try:
            fields = await form(request)
            grant = fields.get("grant_type")
            if grant is None:
                raise OAuthError("invalid_request", "grant_type is missing")
            if grant != GRANT_TYPE:
                raise OAuthError("unsupported_grant_type", f"this endpoint grants {GRANT_TYPE}")
            if fields.get("client_assertion_type") != ASSERTION_TYPE:
                raise OAuthError(
                    "invalid_request", f"client_assertion_type must be {ASSERTION_TYPE}"
                )
            signed = fields.get("client_assertion")
            if signed is None:
                raise OAuthError("invalid_request", "client_assertion is missing")
            # One way to authenticate a client at a time (RFC 6749, 2.3 and 5.2).
            if "client_secret" in fields or "authorization" in request.headers:
                raise OAuthError("invalid_request", "an assertion, and no other credentials")
            address = request.client.host if request.client is not None else ""
            issued = await tokens.issue(address, signed, fields.get("client_id"))
        except OAuthError as error:
            return error.response()
        except errors.DevicesError as error:
            return _refused(error).response()
        except RatesUnavailable as error:
            # Refused while its rate cannot count, with no Retry-After, so the device waits for
            # its backoff, and logged by the rates alone (docs/decisions/0027-rates-without-
            # redis.md).
            return OAuthError("temporarily_unavailable", str(error), 503).response()
        except UNREACHABLE:
            # Redis away after the rates have counted, at the assertions' store, answers alike:
            # one cause, one answer.
            return OAuthError("temporarily_unavailable", UNREACHABLE_DETAIL, 503).response()
        body = {
            "access_token": issued.access_token,
            "token_type": "Bearer",
            "expires_in": issued.expires_in,
        }
        return JSONResponse(body, headers=NO_STORE)

    # The cloud link's control channel, whose path carries its major version.

    async def gone(websocket: WebSocket) -> None:
        """A major that the cloud no longer speaks: the device updates (Update required)."""
        await websocket.send_denial_response(Problem(410, link.GONE).response())

    for major in range(1, link.MAJOR):
        routes.add_api_websocket_route(link.path(major), gone)

    @routes.websocket(link.PATH)
    async def control_channel(websocket: WebSocket) -> None:
        token = bearer(websocket.headers)
        # No refusal is logged: anyone may try, as often as the edge lets them, and a flood
        # would write a line for each (ADR-0012). The access log has them, once it is on.
        try:
            opening = await links.open(token)
        except errors.Unauthenticated as error:
            # The device gets a new token, and connects again after its backoff.
            refusal = Problem(401, str(error), headers=CHALLENGE)
            await websocket.send_denial_response(refusal.response())
            return
        except errors.RateLimited as error:
            refusal = over_the_rate(error.retry_after, str(error))
            await websocket.send_denial_response(refusal.response())
            return
        except errors.Unavailable as error:
            # The device connects again after its backoff, to another replica.
            await websocket.send_denial_response(_unavailable(error).response())
            return
        except Exception:
            # As the API answers a failure of its own (shared.problems): only an attempt whose
            # token verified gets this far, within its device's rate.
            log.exception("a device's connection could not be opened")
            await websocket.send_denial_response(Problem(500).response())
            return
        await websocket.accept()
        await links.serve(WebSocketChannel(websocket), opening)

    return routes


async def call[T](work: Awaitable[T]) -> T:
    """``work``'s result; its errors as the API answers them."""
    try:
        return await work
    except errors.DevicesError as error:
        raise _problem(error) from None


def _problem(error: errors.DevicesError) -> Problem:
    if isinstance(error, errors.RateLimited):
        return over_the_rate(error.retry_after, str(error))
    return problem_of(error, _TYPED, _STATUSES)


def _unavailable(error: errors.Unavailable) -> Problem:
    if error.retry_after is None:
        return Problem(503, str(error))
    return Problem(503, str(error), headers=retry_after_header(error.retry_after))


def _refused(error: errors.DevicesError) -> OAuthError:
    """How the token endpoint answers a device it refuses: ``invalid_client`` only for a key it
    does not hold, after which the device offers set-up, or erases itself if it was leaving
    its home before a factory reset (leave); ``invalid_grant`` for an assertion of a key it
    holds that fails, as RFC 6749 answers a grant that is invalid (5.2), not RFC 7523's
    ``invalid_client``, after which a clock far off would unbind a device. It tries again
    after its backoff after any refusal but the first (the cloud link 3.7, Tokens from the
    server), and after ``authorization_pending``, for a device that the cloud holds for its
    home, in a band of its own, as RFC 8628's device polls (3.5; the cloud link 3.17, Held for
    its home)."""
    match error:
        case errors.RateLimited():
            # Not logged: a flood would fill the logs.
            retry = retry_after_header(error.retry_after)
            return OAuthError("temporarily_unavailable", str(error), 429, headers=retry)
        case errors.UnknownDevice():
            refused = OAuthError("invalid_client", str(error), 401)
        case errors.AssertionInvalid():
            refused = OAuthError("invalid_grant", str(error))
        case errors.AssertionMalformed():
            refused = OAuthError("invalid_request", str(error))
        case errors.DeviceHeld():
            refused = OAuthError("authorization_pending", str(error))
        case _:
            raise error
    log.info("a device's token request was refused", extra={"reason": str(error)})
    return refused


def _answer(outcome: Outcome) -> Answer:
    """The answer to a registration whose challenge was used: the device, new or not, or the
    problem it met."""
    if isinstance(outcome, Registered):
        return Answer(201 if outcome.new else 200, _device(outcome.device))
    problem = _problem(outcome)
    return Answer(problem.status, problem.body())


def _response(answer: Answer) -> Response:
    if answer.status >= 400:
        return JSONResponse(answer.body, answer.status, media_type=MEDIA_TYPE)
    # A first answer kept for idempotency_retention, which a retry gets as it was: its etag,
    # if it has one, stays in the body (the app API 1.10, Requests).
    return JSONResponse(answer.body, answer.status, headers=NO_STORE)


def _device(shown: Shown) -> dict[str, Any]:
    device = shown.device
    body: dict[str, Any] = {"id": str(device.id)}
    if device.name is not None:
        # Absent for a device that an app of 1.4 registered, until someone names it.
        body["name"] = device.name
    if device.description is not None:
        # Absent until its first hello.
        body["kind"] = device.description.kind
        body["model"] = device.description.model
        body["software"] = device.description.software
        # The app API 1.10: what the device reports of its updates, from the cloud link 3.8,
        # and whether it must update, which the cloud says; from 1.11, the cloud's notes of
        # the version available, and the requests that the device takes; from 1.23, by the
        # version of its latest session, or of its latest hello while it is required, which
        # also says which of its fields: channels and waiting_for from the cloud link 3.9.
        given = link.given_by(device, shown.required)
        body["update"] = {"required": shown.required}
        if (fields := link.given_update(device.update, given)) is not None:
            body["update"] |= fields
            if shown.notes is not None:
                body["update"]["notes"] = shown.notes
        if link.takes_requests(device, given):
            body["update"]["actions"] = list(ACTIONS)
    if shown.drop_in and device.drop_in is not None:
        # The app API 1.17: while the service allows Drop In, from a device that takes them,
        # by the version of its latest session from 1.23.
        body["drop_in"] = {"on": device.drop_in, "allowed": device.privacy_allowed}
    if link.opens_setup(device):
        # The app API 1.19: from a device that opens set-up on request, as it last reported
        # it, by the version of its latest session from 1.23.
        body["setup"] = {"open": device.setup}
    if device.held:
        # The app API 1.21: while the cloud holds it for its home, and absent otherwise.
        body["held"] = True
    body["connected"] = shown.connected
    body["create_time"] = instant(device.create_time)
    body["etag"] = device.etag
    return body

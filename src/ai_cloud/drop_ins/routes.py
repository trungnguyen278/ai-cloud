# SPDX-License-Identifier: MIT
"""Drop In's endpoints in the app API 1.17, and 1.20's deletion of the records at once
(platform/protocols/app/README.md, Dropping in). Each body is read and checked here (SEC-14);
the service does the rest. An answer that carries a token is never stored by a cache (RFC
9111, 5.2.2.5), and no side logs it."""

from collections.abc import Awaitable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ai_cloud.drop_ins.domain import errors
from ai_cloud.drop_ins.domain.model import DropIn, Started
from ai_cloud.drop_ins.service import DropInsService
from ai_cloud.shared.app_api import (
    API,
    NO_STORE,
    PROTOCOL,
    StatusProblems,
    TypedProblems,
    bearer_token,
    idempotency_key,
    instant,
    item_id,
    json_body,
    over_the_rate,
    page_request,
    problem_of,
)
from ai_cloud.shared.problems import Problem
from ai_cloud.shared.protocols import protocol_schema

# The problems the app acts on (the app API, Errors), with their titles.
_TYPED: TypedProblems = {
    errors.RoleRequired: ("role_required", 403, "Role required"),
    errors.DropInUnavailable: ("drop_in_unavailable", 409, "Drop In unavailable"),
    errors.DropInNotAllowed: ("drop_in_not_allowed", 409, "Drop In not allowed"),
    errors.DeviceBusy: ("device_busy", 409, "Device busy"),
    errors.DeviceNotConnected: ("device_not_connected", 409, "Device not connected"),
}
# Any other problem is about:blank.
_STATUSES: StatusProblems = {
    errors.Unauthenticated: 401,
    errors.NotFound: 404,
    errors.IdempotencyKeyBusy: 409,
    errors.IdempotencyKeyReused: 422,
    # A device's answer that the app API does not name: a bad answer from upstream (RFC 9110,
    # 15.6.3); and neither a join nor a refusal in time (the app API 1.17, Dropping in), nor
    # the room's opening, as a gateway that timed out (15.6.5).
    errors.DeviceFailed: 502,
    errors.DeviceTimedOut: 504,
}


def router(service: DropInsService) -> APIRouter:
    """Drop In's routes."""
    start_schema = protocol_schema(PROTOCOL, "drop_in_start_request")
    routes = APIRouter()

    @routes.post(API + "/homes/{home_id}/drop-ins")
    async def start(home_id: str, request: Request) -> Response:
        access_token = bearer_token(request)
        principal = await call(service.authenticate(access_token))
        body = await json_body(request, start_schema)
        key = await idempotency_key(request)
        started = await call(
            service.start(
                access_token, principal, item_id(home_id), item_id(body["device_id"]), key
            )
        )
        return JSONResponse(_started(started), 201, headers=NO_STORE)

    @routes.post(API + "/homes/{home_id}/drop-ins/{drop_in_id}:end")
    async def end(home_id: str, drop_in_id: str, request: Request) -> Response:
        principal = await call(service.authenticate(bearer_token(request)))
        ended = await call(service.end(principal, item_id(home_id), item_id(drop_in_id)))
        return JSONResponse(_drop_in(ended), headers=NO_STORE)

    # The records.

    @routes.get(API + "/homes/{home_id}/drop-ins")
    async def list_records(home_id: str, request: Request) -> Response:
        principal = await call(service.authenticate(bearer_token(request)))
        page_size, before = page_request(request)
        page = await call(service.records(principal, item_id(home_id), page_size, before))
        body = {
            "drop_ins": [_drop_in(drop_in) for drop_in in page.items],
            "next_page_token": page.next_page_token,
        }
        return JSONResponse(body, headers=NO_STORE)

    @routes.get(API + "/homes/{home_id}/drop-ins/{drop_in_id}")
    async def read_record(home_id: str, drop_in_id: str, request: Request) -> Response:
        principal = await call(service.authenticate(bearer_token(request)))
        found = await call(service.record(principal, item_id(home_id), item_id(drop_in_id)))
        return JSONResponse(_drop_in(found), headers=NO_STORE)

    @routes.delete(API + "/homes/{home_id}/drop-ins/{drop_in_id}")
    async def delete_record(home_id: str, drop_in_id: str, request: Request) -> Response:
        principal = await call(service.authenticate(bearer_token(request)))
        await call(service.delete(principal, item_id(home_id), item_id(drop_in_id)))
        return Response(status_code=204)

    # It has no body, as sessions:deleteOthers has none: one sent is not read.
    @routes.post(API + "/homes/{home_id}/drop-ins:deleteEnded")
    async def delete_ended_records(home_id: str, request: Request) -> Response:
        principal = await call(service.authenticate(bearer_token(request)))
        await call(service.delete_ended(principal, item_id(home_id)))
        return Response(status_code=204)

    return routes


async def call[T](work: Awaitable[T]) -> T:
    """``work``'s result; its errors as the API answers them."""
    try:
        return await work
    except errors.DropInsError as error:
        raise _problem(error) from None


def _problem(error: errors.DropInsError) -> Problem:
    if isinstance(error, errors.RateLimited):
        return over_the_rate(error.retry_after, str(error))
    return problem_of(error, _TYPED, _STATUSES)


def _started(started: Started) -> dict[str, Any]:
    body = _drop_in(started.drop_in)
    if started.media is not None:
        body["media"] = {"livekit": {"url": started.media.url, "token": started.media.token}}
    return body


def _drop_in(drop_in: DropIn) -> dict[str, Any]:
    """A Drop In that its device took ($defs/drop_in): under way, or a record."""
    assert drop_in.start_time is not None  # the service answers no other
    body: dict[str, Any] = {"id": str(drop_in.id), "device_id": str(drop_in.device_id)}
    if drop_in.device_name is not None:
        body["device_name"] = drop_in.device_name
    body |= {
        "member_id": str(drop_in.member_id),
        "display_name": drop_in.display_name,
        "start_time": instant(drop_in.start_time),
    }
    if drop_in.end_time is not None:
        body["end_time"] = instant(drop_in.end_time)
        body["end_reason"] = drop_in.end_reason
    return body

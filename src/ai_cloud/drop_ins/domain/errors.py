# SPDX-License-Identifier: MIT
"""Why a Drop In's request fails, as the app API 1.17 names each (Dropping in). Each error's
text says what went wrong, and never a value that the request carried (SEC-5)."""

import math


class DropInsError(Exception):
    """A request about Drop Ins that the cloud refuses."""


class Unauthenticated(DropInsError):
    """The access token is missing, invalid or expired, or its session ended: 401."""


class RoleRequired(DropInsError):
    """The person's role in the home does not allow the request: the owner alone deletes a
    Drop In's record: 403."""


class NotFound(DropInsError):
    """No such home among the account's, no such device in it, or no such Drop In that the
    person may see: 404 (SEC-6)."""


class IdempotencyKeyBusy(DropInsError):
    """The first request with this key still runs: 409, about:blank."""


class IdempotencyKeyReused(DropInsError):
    """The key was used for another request: 422."""


class DropInUnavailable(DropInsError):
    """The service's switch is off, or the device takes no Drop In: 409."""


class DropInNotAllowed(DropInsError):
    """The device does not take a Drop In now: its setting, its privacy class or its mute
    does not allow it, which the problem does not tell apart: 409."""


class DeviceBusy(DropInsError):
    """The device is in another conversation, a Drop In included: 409."""


class DeviceNotConnected(DropInsError):
    """The device's control channel is not open: 409."""


class RateLimited(DropInsError):
    """Past a rate of the requests relayed to the devices: 429, with ``retry_after`` (the app
    API 1.22, How often a device is asked)."""

    def __init__(self, retry_after: float) -> None:
        # In whole seconds, as Retry-After says it: 0.2 s rounded would be 0.
        super().__init__(f"over the rate: retry after {math.ceil(retry_after)} s")
        self.retry_after = retry_after


class DeviceFailed(DropInsError):
    """The device answered with an error that the app API does not name: 502."""


class DeviceTimedOut(DropInsError):
    """The device neither joined nor refused in time, or LiveKit did not open the room in
    time, and the cloud ended the Drop In: 504."""

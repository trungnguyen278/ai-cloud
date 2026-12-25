# SPDX-License-Identifier: MIT
"""What can go wrong with the devices' use cases. Messages say what happened, in a few words
for the logs and the error's description; never a token, a challenge or a registration."""

import math


class DevicesError(Exception):
    """An error of the devices' use cases."""


class Unauthenticated(DevicesError):
    """An access token is missing, malformed, expired, or its session has ended; or a
    device's is no longer its registration's."""


class Unavailable(DevicesError):
    """The cloud cannot take a device's connection now: the device connects again after its
    backoff, and no sooner than ``retry_after`` seconds if the cloud knows when it can."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RateLimited(DevicesError):
    def __init__(self, retry_after: float) -> None:
        # In whole seconds, as Retry-After says it: 0.2 s rounded would be 0.
        super().__init__(f"over the rate: retry after {math.ceil(retry_after)} s")
        self.retry_after = retry_after


class NotFound(DevicesError):
    """No such home among the account's, or no such device in the home."""


class PreconditionFailed(DevicesError):
    """The device has changed since the ETag that the request's If-Match named."""


class EtagMismatch(DevicesError):
    """The device has changed since the etag that the request's body brought."""


class RegistrationInvalid(DevicesError):
    """A device's registration does not verify, or its challenge is unknown, expired, used,
    or another account's or home's."""


class DeviceTaken(DevicesError):
    """The device is in another home, or its key or its identifier is another device's."""


class DeviceLimitReached(DevicesError):
    """The home has as many devices as it may have."""


class IdempotencyKeyBusy(DevicesError):
    """The first request with this Idempotency-Key still runs: the app tries again."""


class IdempotencyKeyReused(DevicesError):
    """This Idempotency-Key was used for another request."""


class UnknownDevice(DevicesError):
    """No device holds the key an assertion names: it was never registered, or was removed
    or revoked. The device offers set-up."""


class AssertionMalformed(DevicesError):
    """A device's assertion is no JWT, or names no key: the device tries again later."""


class AssertionInvalid(DevicesError):
    """A device's assertion does not verify, or is used again, although the cloud holds its
    key: the device tries again later."""


class DeviceHeld(DevicesError):
    """A device's assertion passes every check, but names another registration than the one
    that bound it into its home, or none from a device that has named it: the cloud holds the
    device until a person of its home sets it up again or confirms it (the cloud link 3.17,
    Held for its home)."""


class DeviceNotConnected(DevicesError):
    """The device's control channel is not open, so it cannot take an update request now, nor
    a change of its Drop In setting."""


class DeviceUnsupported(DevicesError):
    """The device takes no update request: it speaks the cloud link 3.8 or earlier, or does
    not update itself."""


class DropInUnavailable(DevicesError):
    """The service does not allow Drop In now, or the device takes none: its latest hello is of
    the cloud link 3.14 or earlier, or carries no drop_in, or it answered not_supported (the app
    API 1.17, Dropping in)."""


class UpdateUnavailable(DevicesError):
    """The device's channel does not offer it the version asked, now."""


class UpdateInProgress(DevicesError):
    """The device has started an install: of another version, to install; of that version,
    which can no longer be cancelled, to cancel."""


class UnknownChannel(DevicesError):
    """The device cannot follow the channel asked."""


class DeviceTimedOut(DevicesError):
    """The device did not answer a request within device_answer_timeout: the request may have
    reached it."""


class DeviceFailed(DevicesError):
    """The device answered a request with an error that the app API does not name, or with a
    device.changed that lacks what the request changes, or its answer could not be kept."""

# SPDX-License-Identifier: MIT
"""The devices' use cases: challenges, registrations, a home's devices and their names, the
devices' access tokens, what goes when a home or an account does, the owner's update
requests (ai-platform ADR-0012, ADR-0013 and ADR-0017, its app API 1.11, and the cloud link
3.9), and their Drop In's setting, which the cloud relays as one (ai-platform's ADR-0027,
decisions 2 and 6; the app API 1.17, Dropping in; the cloud link 3.15, Drop In), and a
request to open set-up, which the cloud relays as one too (ai-platform's ADR-0029; the app API
1.19, Opening set-up; the cloud link 3.16, Opening set-up), and a device held for its home, which
gets no token until a person of its home sets it up again or confirms it (ai-platform's
ADR-0032; the cloud link 3.17, Held for its home; the app API 1.21). A device
removed, or gone with its home, is hinted at, so that its control channel ends
(docs/decisions/0011-control-channels.md); one that leaves its home is removed as here by its
own control channel (links.py), which also carries the requests to the device
(docs/decisions/0015-update-notices-and-requests.md).

A registration and a removal hold their home, as the ports say. A registration uses its
challenge first of all, and keeps its answer in the same transaction, whatever it is: so a
challenge works once, a retry gets the first answer, and nothing is tried twice on one
challenge.

A rename publishes no domain event, as the accounts' renames do not: no other module acts on
a device's name, and an event's data holds no personal data
(docs/decisions/0009-domain-events.md).
"""

import contextlib
import logging
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from ai_cloud.accounts.api import AccountDeleted, HomeDeleted, MemberRemoved
from ai_cloud.devices.domain import assertion, holds, link, registration
from ai_cloud.devices.domain.errors import (
    AssertionInvalid,
    DeviceFailed,
    DeviceHeld,
    DeviceLimitReached,
    DeviceNotConnected,
    DevicesError,
    DeviceTaken,
    DeviceUnsupported,
    DropInUnavailable,
    EtagMismatch,
    IdempotencyKeyBusy,
    IdempotencyKeyReused,
    NotFound,
    PreconditionFailed,
    RateLimited,
    RegistrationInvalid,
    Unauthenticated,
    UnknownChannel,
    UnknownDevice,
    UpdateInProgress,
    UpdateUnavailable,
)
from ai_cloud.devices.domain.model import (
    Answer,
    Binding,
    Challenge,
    Device,
    DeviceToken,
    IssuedChallenge,
    Registered,
    Shown,
    Target,
    TokenHolder,
    binding,
    challenge_hash,
    identifier,
    named_again,
    new_challenge,
    renamed,
)
from ai_cloud.devices.domain.requests import (
    DROP_IN_CONFIGURE,
    SETUP_OPEN,
    ConversationStart,
    DeviceRequest,
    Replied,
    Reply,
)
from ai_cloud.devices.ports import (
    Assertions,
    DropInSwitch,
    Hints,
    Lowests,
    People,
    Presence,
    Releases,
    Requests,
    Sessions,
    Store,
    Transaction,
)
from ai_cloud.devices.settings import DevicesSettings
from ai_cloud.shared.app_api import AppApiSettings, IdempotencyKey, Page, page_of
from ai_cloud.shared.etags import Broken, Condition
from ai_cloud.shared.events import Event
from ai_cloud.shared.jose import SigningKeys, TokenError, TokenSettings
from ai_cloud.shared.rates import RateLimiter, RatesUnavailable, address_subject
from ai_cloud.shared.redis import UNREACHABLE

log = logging.getLogger(__name__)

# What a registration ends in, once its challenge is used: the device, or why not.
type Outcome = Registered | RegistrationInvalid | DeviceTaken | DeviceLimitReached

# The devices' access tokens (RFC 9068): for the device's side of the cloud, its control
# channel. The app's have the audience app, so that neither passes for the other.
ACCESS_TOKEN_TYPE = "at+jwt"  # RFC 9068, 2.1
DEVICE_AUDIENCE = "device"
# What a device's access token must hold: those the cloud gives it, which the control channel
# reads.
_ACCESS_CLAIMS = ("iss", "sub", "aud", "client_id", "iat", "exp")


def now() -> datetime:
    return datetime.now(UTC)


async def hint(hints: Hints, device_ids: Collection[UUID]) -> None:
    """Hint that these devices' standing changed, so that the replicas that hold their
    control channels check them. A hint that cannot be sent is lost as one in flight may be:
    the replicas' next check finds what it would have said."""
    try:
        await hints.publish(device_ids)
    except Exception:
        log.warning(
            "a hint about devices could not be sent: their next check will find it",
            exc_info=True,
        )


async def forget_sessions(sessions: Sessions, device_ids: Collection[UUID]) -> None:
    """Forget the sessions of these devices, removed from their homes. Those that cannot be
    forgotten lapse, and no device resumes them meanwhile: one resumes a session only under
    the registration that it began under (the cloud link, SEC-6)."""
    try:
        await sessions.forget(device_ids)
    except Exception:
        log.warning(
            "the sessions of removed devices could not be forgotten: they lapse",
            exc_info=True,
        )


class DevicesService:
    def __init__(
        self,
        *,
        settings: DevicesSettings,
        app_api: AppApiSettings,
        store: Store,
        people: People,
        presence: Presence,
        sessions: Sessions,
        hints: Hints,
        challenge_rate: RateLimiter,
        relay_rate: RateLimiter,
        lowests: Lowests,
        releases: Releases,
        requests: Requests,
        drop_ins: DropInSwitch,
    ) -> None:
        """``relay_rate`` counts the requests relayed to the devices, for each account and for
        each device, in that order; ``releases`` are those that the channels offer, whose notes
        the app reads; ``requests`` carries the owner's requests to the devices; ``drop_ins``
        says whether the service allows Drop In, at each decision."""
        self._settings = settings
        self._store = store
        self._people = people
        self._presence = presence
        self._sessions = sessions
        self._hints = hints
        self._challenge_rate = challenge_rate
        self._relay_rate = relay_rate
        self._lowests = lowests
        self._releases = releases
        self._requests = requests
        self._drop_ins = drop_ins
        self._challenge_lifetime = timedelta(seconds=settings.challenge_lifetime)
        self._retention = timedelta(seconds=app_api.idempotency_retention)

    async def authenticate(self, access_token: str) -> UUID:
        """The account an app's access token speaks for."""
        return await self._people.account(access_token)

    # Adding a device.

    async def issue_challenge(self, account_id: UUID, home_id: UUID) -> IssuedChallenge:
        """A challenge to register one device into the home, for the owner or a member."""
        wait = await self._challenge_rate.wait(str(account_id))
        if wait > 0:
            raise RateLimited(wait)
        await self._check_in_home(account_id, home_id)
        challenge = new_challenge()
        hashed = challenge_hash(challenge)
        moment = now()
        issued = Challenge(home_id, account_id, moment, moment + self._challenge_lifetime)
        async with self._store.transaction() as store:
            await store.add_challenge(hashed, issued)
        # Checked again, now that it is stored. A deletion of the home, of the person's place
        # in it, or of the account, that came since the first check finds the challenge, or
        # comes before this one, which forgets it: none outlives what it was issued for.
        try:
            await self._check_in_home(account_id, home_id)
        except DevicesError:
            async with self._store.transaction() as store:
                await store.forget_challenge(hashed)
            raise
        log.info(
            "device challenge issued", extra={"home": str(home_id), "account": str(account_id)}
        )
        return IssuedChallenge(challenge, self._settings.server, self._settings.challenge_lifetime)

    async def register(
        self,
        account_id: UUID,
        home_id: UUID,
        signed: str,
        name: str | None,
        key: IdempotencyKey,
        answer: Callable[[Outcome], Answer],
    ) -> Answer:
        """Register the device that signed ``signed`` into the home, with the name it gives
        itself, if the app sent one; and give what ``answer`` makes of the outcome: the first
        answer again, for a retry."""
        if not await self._people.in_home(account_id, home_id):
            raise NotFound("no such home among the account's")
        moment = now()
        async with self._store.transaction() as store:
            first = await self._first_answer(store, account_id, key, moment)
            if first is not None:
                return first
            challenge = registration.challenge_of(signed)
            if challenge is None:
                raise RegistrationInvalid("it names no challenge")
            await store.hold_home(home_id)
            used = await store.use_challenge(challenge_hash(challenge), home_id, account_id, moment)
            if not used:
                raise RegistrationInvalid("its challenge is unknown, expired, used, or another's")
            # The challenge is used, whatever follows: the answer is kept with it.
            outcome: Outcome
            try:
                outcome = await self._bind(store, home_id, signed, name, moment)
            except (RegistrationInvalid, DeviceTaken, DeviceLimitReached) as refusal:
                outcome = refusal
            given = answer(outcome)
            shown = outcome.device.device.id if isinstance(outcome, Registered) else None
            await store.add_first_answer(account_id, key, home_id, shown, given, moment)
        _log_registration(home_id, outcome)
        return given

    # A home's devices.

    async def devices(
        self, account_id: UUID, home_id: UUID, page_size: int, after: UUID | None
    ) -> Page[Shown]:
        """A page of the home's devices, in the order of their identifiers, from the one
        after ``after``, for anyone in it."""
        if not await self._people.in_home(account_id, home_id):
            raise NotFound("no such home among the account's")
        async with self._store.transaction() as store:
            found = await store.devices(home_id, after=after, limit=page_size + 1)
        page = page_of(found, page_size, lambda device: device.id)
        return Page(await self._shown(page.items), page.next_page_token)

    async def device(self, account_id: UUID, home_id: UUID, device_id: UUID) -> Shown:
        """One of the home's devices, for anyone in it."""
        if not await self._people.in_home(account_id, home_id):
            raise NotFound("no such home among the account's")
        return (await self._shown([await self._device_in(home_id, device_id)]))[0]

    async def rename(
        self,
        account_id: UUID,
        home_id: UUID,
        device_id: UUID,
        name: str,
        condition: Condition,
    ) -> Shown:
        """Rename one of the home's devices, for the owner or a member, if it meets
        ``condition``."""
        await self._check_in_home(account_id, home_id)
        async with self._store.transaction() as store:
            device = await store.hold_device(device_id)
            if device is None or device.home_id != home_id:
                raise NotFound("no such device in the home")
            match condition.broken(device.etag):
                case Broken.IF_MATCH:
                    raise PreconditionFailed("the device changed since that ETag")
                case Broken.ETAG:
                    raise EtagMismatch("the device changed since it was read")
            device = renamed(device, name)
            await store.save_name(device)
        log.info("device renamed", extra={"home": str(home_id), "device": str(device_id)})
        return (await self._shown([device]))[0]

    async def remove(self, account_id: UUID, home_id: UUID, device_id: UUID) -> None:
        """Remove a device from the home, which revokes it, for the owner or a member: the
        cloud forgets its key."""
        await self._check_in_home(account_id, home_id)
        async with self._store.transaction() as store:
            await store.hold_home(home_id)
            if not await store.remove_device(home_id, device_id):
                raise NotFound("no such device in the home")
        log.info("device removed", extra={"home": str(home_id), "device": str(device_id)})
        # Its session goes, and its control channel ends with bye revoked.
        await forget_sessions(self._sessions, [device_id])
        await hint(self._hints, [device_id])

    async def ask_update(
        self, account_id: UUID, home_id: UUID, device_id: UUID, request: DeviceRequest
    ) -> Shown:
        """Relay ``request`` to one of the home's devices, for the owner or a member; the
        device, as its answer leaves it (the app API 1.11, Updating a device). The cloud
        answers itself for a device that takes no such request, and for one whose control
        channel is not open, and past the rates of the requests relayed (the app API 1.22, How
        often a device is asked)."""
        await self._check_in_home(account_id, home_id)
        device = await self._device_in(home_id, device_id)
        # By the version that the app reads its actions by: its latest hello's while it is
        # required, which then installs that update by itself, and is not connected (the app
        # API 1.23, Reading a home's devices, and 1.11, Updating a device).
        required = device.id in await self._required([device])
        if not link.takes_requests(device, link.given_by(device, required)):
            raise DeviceUnsupported("the device takes no update request")
        reply = await self._relay(account_id, device_id, request)
        log.info(
            "a device was asked to update",
            extra={
                "home": str(home_id),
                "device": str(device_id),
                "request": request.type,
                "reply": str(reply),
            },
        )
        match reply:
            case Reply.CHANGED:
                pass
            case Reply.UPDATE_UNAVAILABLE:
                raise UpdateUnavailable("the device's channel does not offer that version")
            case Reply.UPDATE_IN_PROGRESS:
                raise UpdateInProgress("the device has started an install")
            case Reply.UNKNOWN_CHANNEL:
                raise UnknownChannel("the device cannot follow that channel")
            case Reply.UNSUPPORTED:
                raise DeviceUnsupported("the device takes no update request")
            case Reply.NOT_CONNECTED:
                raise DeviceNotConnected("the device's control channel is not open")
            case _:
                # Reply.FAILED: another error, or an answer that could not be kept.
                raise DeviceFailed("the device's answer could not be taken")
        # As its answer left it, which the registry now keeps.
        return (await self._shown([await self._device_in(home_id, device_id)]))[0]

    async def configure_drop_in(
        self, account_id: UUID, home_id: UUID, device_id: UUID, on: bool
    ) -> Shown:
        """Turn the Drop In of one of the home's devices on or off, for the owner and the
        members, as an update request is relayed; the device, as its answer leaves it (the app
        API 1.18, Dropping in). The cloud answers itself while the service does not allow Drop
        In, for a device that takes none, for one whose control channel is not open, and past
        the rates of the requests relayed when it turns Drop In on, in that order: turning it
        off is never refused for them, so that a person of the home can stop at once anyone who
        hears the room (the app API 1.22, How often a device is asked)."""
        if not await self._people.in_home(account_id, home_id):
            raise NotFound("no such home among the account's")
        device = await self._device_in(home_id, device_id)
        if not await self._drop_ins.allowed():
            raise DropInUnavailable("the service does not allow Drop In")
        if not link.takes_drop_ins(device):
            raise DropInUnavailable("the device takes no Drop In")
        reply = await self._relay(
            account_id, device_id, DeviceRequest(DROP_IN_CONFIGURE, on=on), counted=on
        )
        log.info(
            "a device's Drop In was set",
            extra={"home": str(home_id), "device": str(device_id), "on": on, "reply": str(reply)},
        )
        match reply:
            case Reply.CHANGED:
                pass
            case Reply.UNSUPPORTED:
                raise DropInUnavailable("the device takes no Drop In")
            case Reply.NOT_CONNECTED:
                raise DeviceNotConnected("the device's control channel is not open")
            case _:
                # Reply.FAILED: an error that this request does not name (the app API 1.17,
                # Dropping in), or an answer that could not be kept.
                raise DeviceFailed("the device's answer could not be taken")
        return (await self._shown([await self._device_in(home_id, device_id)]))[0]

    async def open_setup(self, account_id: UUID, home_id: UUID, device_id: UUID) -> Shown:
        """Ask one of the home's devices to open set-up, for the owner and the members, as an
        update request is relayed; the device, as its answer leaves it (the app API 1.19,
        Opening set-up). The cloud answers itself for a device that does not open set-up on
        request, for one whose control channel is not open, and past the rates of the requests
        relayed (the app API 1.22), in that order. A device whose set-up is open already
        answers the same, so a request repeated finds what the first did."""
        await self._check_in_home(account_id, home_id)
        device = await self._device_in(home_id, device_id)
        if not link.opens_setup(device):
            raise DeviceUnsupported("the device does not open set-up on request")
        reply = await self._relay(account_id, device_id, DeviceRequest(SETUP_OPEN))
        log.info(
            "a device was asked to open set-up",
            extra={"home": str(home_id), "device": str(device_id), "reply": str(reply)},
        )
        match reply:
            case Reply.CHANGED:
                pass
            case Reply.UNSUPPORTED:
                raise DeviceUnsupported("the device does not open set-up on request")
            case Reply.NOT_CONNECTED:
                raise DeviceNotConnected("the device's control channel is not open")
            case _:
                # Reply.FAILED: an error that this request does not name (the cloud link 3.16,
                # Opening set-up), or an answer that could not be kept.
                raise DeviceFailed("the device's answer could not be taken")
        return (await self._shown([await self._device_in(home_id, device_id)]))[0]

    async def confirm(self, account_id: UUID, home_id: UUID, device_id: UUID) -> Shown:
        """Confirm one of the home's devices that the cloud holds, for the owner and the
        members, so that its next request for a token gets one: the registration that its
        latest held request named binds it (the app API 1.21, Confirming a held device; the
        cloud link 3.17, Held for its home). A device that is not held gets nothing from it, and
        the same answer, so a request repeated finds what the first did."""
        await self._check_in_home(account_id, home_id)
        async with self._store.transaction() as store:
            device = await store.hold_device(device_id)
            if device is None or device.home_id != home_id:
                raise NotFound("no such device in the home")
            was_held = device.held
            if was_held:
                device = replace(device, bond=holds.confirmed(device.bond))
                await store.save_bond(device_id, device.bond)
        if was_held:
            log.info(
                "a held device was confirmed",
                extra={"home": str(home_id), "device": str(device_id)},
            )
        return (await self._shown([device]))[0]

    # Drop Ins, which the drop-ins module opens and keeps.

    async def target(self, home_id: UUID, device_id: UUID) -> Target | None:
        """What the cloud knows of one of the home's devices for a Drop In on it; None if the
        home holds no such device."""
        async with self._store.transaction() as store:
            device = await store.device(device_id)
        if device is None or device.home_id != home_id:
            return None
        return Target(
            device_id=device.id,
            name=device.name,
            takes=link.takes_drop_ins(device),
            on=device.drop_in is True,
            allowed=device.privacy_allowed,
            connection=await self._presence.connection(device_id),
        )

    async def count_relay(self, account_id: UUID, device_id: UUID) -> float:
        """0 if the rates of the requests relayed take one more from the account to the device,
        which counts against both; otherwise the seconds until both would, and nothing counts
        (the app API 1.22, How often a device is asked). ``RatesUnavailable`` if they cannot be
        counted now."""
        return await self._relay_rate.wait(str(account_id), str(device_id))

    async def give_back_relay(self, account_id: UUID, device_id: UUID) -> None:
        """Give back what ``count_relay`` counted, for a request that the device was not asked
        after all (the app API 1.22, How often a device is asked). While the rates cannot
        count, it stays counted, which errs toward the rates, and the rates log why."""
        with contextlib.suppress(RatesUnavailable):
            await self._relay_rate.give_back(str(account_id), str(device_id))

    async def start(
        self, device_id: UUID, connection: UUID, start: ConversationStart, *, by: float
    ) -> Replied:
        """Send a Drop In's conversation.start in the session that ``connection`` holds, as an
        update request is relayed; why the session could not take it, unsent, or the device's
        refusal. ``DeviceTimedOut`` if none came by the loop's time ``by``: a device that joins
        the room answers nothing (the cloud link 3.15, Drop In)."""
        request = DeviceRequest(link.CONVERSATION_START, start=start)
        return await self._requests.ask(device_id, connection, request, by=by)

    # Helpers.

    async def _relay(
        self, account_id: UUID, device_id: UUID, request: DeviceRequest, *, counted: bool = True
    ) -> Reply:
        """The device's reply to ``request``, relayed for the account to the connection that the
        presence names, on whichever replica; ``DeviceNotConnected`` when none does,
        ``RateLimited`` past the rates of the requests relayed, unless the request is not
        ``counted``, and ``DeviceTimedOut`` when no reply comes within
        ``device_answer_timeout``. What the device was not asked, since its session could not
        take it or Redis could not carry it, does not count."""
        connection = await self._presence.connection(device_id)
        if connection is None:
            raise DeviceNotConnected("the device's control channel is not open")
        if counted:
            wait = await self.count_relay(account_id, device_id)
            if wait > 0:
                raise RateLimited(wait)
        try:
            replied = await self._requests.ask(device_id, connection, request)
        except UNREACHABLE:
            if counted:
                await self.give_back_relay(account_id, device_id)
            raise
        if counted and not replied.sent:
            await self.give_back_relay(account_id, device_id)
        return replied.reply

    async def _device_in(self, home_id: UUID, device_id: UUID) -> Device:
        async with self._store.transaction() as store:
            device = await store.device(device_id)
        if device is None or device.home_id != home_id:
            raise NotFound("no such device in the home")
        return device

    async def _bind(
        self, store: Transaction, home_id: UUID, signed: str, name: str | None, moment: datetime
    ) -> Registered:
        """The device that signed the registration, in the home: as it was, or new there with
        ``name``."""
        verified = registration.verify(signed, audience=self._settings.server)
        holder = await store.device(verified.device_id)
        placed = binding(home_id, holder, await store.key_holder(verified.key.thumbprint))
        if placed is Binding.TAKEN:
            raise DeviceTaken("the cloud holds its identifier or its key elsewhere")
        if placed is Binding.SAME:
            # Held, for a rename may race this: removing it, or its home, waits for the challenge.
            held = await store.hold_device(verified.device_id)
            assert held is not None
            if (named := named_again(held, name)) is not None:
                held = named
                await store.save_name(held)
            # Set up again by a person of its home: this registration binds it, which lifts any
            # hold for its next request (the cloud link 3.17, Held for its home).
            held = replace(held, bond=holds.bound(verified.jti))
            await store.save_bond(held.id, held.bond)
            return Registered((await self._shown([held]))[0], new=False)
        # The limit counts new devices only: a full home takes back one that lost its state.
        if await store.count_devices(home_id) >= self._settings.devices_per_home:
            raise DeviceLimitReached(f"a home has {self._settings.devices_per_home} at most")
        device = Device(
            id=verified.device_id,
            home_id=home_id,
            create_time=moment,
            description=None,
            name=name,
            version=1,
            bond=holds.bound(verified.jti),
        )
        if not await store.add_device(device, verified.key):
            raise DeviceTaken("another registration took its identifier or its key meanwhile")
        # Its key was nobody's: no connection of it can be open, nor can a hello have come.
        return Registered(Shown(device, connected=False, required=False), new=True)

    async def _shown(self, devices: Sequence[Device]) -> tuple[Shown, ...]:
        """``devices`` as the app sees them: whether the control channel of each is open now,
        whether the cloud would refuse its latest hello now, under the lowests it allows, the
        notes of the release that it reports as available, and whether the app sees its Drop
        In: the service's switch is read only for devices that take them."""
        connected = await self._presence.connected([device.id for device in devices])
        required = await self._required(devices)
        takes = {device.id for device in devices if link.takes_drop_ins(device)}
        if takes and not await self._drop_ins.allowed():
            takes = set()
        return tuple(
            Shown(
                device,
                device.id in connected,
                device.id in required,
                self._notes(device),
                device.id in takes,
            )
            for device in devices
        )

    async def _required(self, devices: Sequence[Device]) -> set[UUID]:
        """Those of ``devices`` whose latest hello the cloud would refuse now, under the lowests
        it allows: they must update before they work with the cloud again."""
        described = [
            (device, device.description) for device in devices if device.description is not None
        ]
        if not described:
            return set()
        allowed = await self._lowests.allowed(
            {(description.kind, description.model) for _, description in described}
        )
        return {
            device.id
            for device, description in described
            if link.required(allowed, device.link, description)
        }

    def _notes(self, device: Device) -> str | None:
        """The address of the notes of the version that ``device`` reports as available, as
        its channel's file gives it (the app API 1.11, Reading a home's devices: notes)."""
        update, described = device.update, device.description
        if update is None or described is None or update.channel is None:
            return None
        if update.available is None:
            return None
        return self._releases.notes(
            update.channel, described.kind, described.model, update.available
        )

    async def _first_answer(
        self, store: Transaction, account_id: UUID, key: IdempotencyKey, moment: datetime
    ) -> Answer | None:
        """The first answer to a retry, or ``None`` for a first request. The key stays held
        until the transaction ends."""
        if not await store.hold_idempotency_key(account_id, key.key):
            raise IdempotencyKeyBusy("the first request with this key still runs")
        first = await store.first_answer(account_id, key.key, since=moment - self._retention)
        if first is None:
            return None
        if first.fingerprint != key.fingerprint:
            raise IdempotencyKeyReused("this key was used for another request")
        return first.answer

    async def _check_in_home(self, account_id: UUID, home_id: UUID) -> None:
        """That the account is a person of the home, who manages its devices: the owner or a
        member (the app API 1.18, What each role may do)."""
        if not await self._people.in_home(account_id, home_id):
            raise NotFound("no such home among the account's")


class DeviceTokens:
    """The token endpoint's use case: a device proves who it is with an assertion that its key
    signs, and gets an access token for its control channel (the cloud link's Tokens from the
    server; RFC 7523, 2.2)."""

    def __init__(
        self,
        *,
        settings: DevicesSettings,
        tokens: TokenSettings,
        keys: SigningKeys,
        store: Store,
        assertions: Assertions,
        token_rate: RateLimiter,
    ) -> None:
        self._settings = settings
        self._tokens = tokens
        self._keys = keys
        self._store = store
        self._assertions = assertions
        self._token_rate = token_rate
        # The token endpoint's URL, as the device makes it from the server it was registered
        # with: without a trailing slash, then the path.
        self._audience = settings.server.rstrip("/") + assertion.TOKEN_PATH
        self._leeway = timedelta(seconds=tokens.leeway)

    async def issue(self, address: str, signed: str, client_id: str | None) -> DeviceToken:
        """An access token for the device whose key signed ``signed``, asked for from
        ``address``. ``client_id``, if the request has one, names the same device (RFC 7521,
        4.2). ``AssertionMalformed`` if the assertion is no JWT or names no key;
        ``UnknownDevice`` if the cloud holds no such key; ``AssertionInvalid`` if the
        assertion does not verify, or was used before; ``DeviceHeld`` if it passes all of that,
        but the cloud holds the device for its home (the cloud link 3.17, Held for its home)."""
        subject = address_subject(address, self._settings.token_rate.ipv6_prefix)
        wait = await self._token_rate.wait(subject)
        if wait > 0:
            raise RateLimited(wait)
        kid = assertion.key_of(signed)
        async with self._store.transaction() as store:
            held = await store.device_key(kid)
        if held is None:
            raise UnknownDevice("no device holds this key")
        asserted = assertion.verify(
            signed,
            held.jwk,
            held.device_id,
            audience=self._audience,
            leeway=self._tokens.leeway,
        )
        if client_id is not None and identifier(client_id) != held.device_id:
            raise AssertionInvalid("client_id names another device")
        # Once it has verified, so that only the device itself can use an assertion up.
        until = asserted.expire_time + self._leeway
        if not await self._assertions.first_use(held.device_id, asserted.jti, until):
            raise AssertionInvalid("this assertion was used before")
        device = str(held.device_id)
        await self._hold(held.device_id, asserted.registration)
        issued = int(now().timestamp())
        lifetime = self._settings.access_lifetime
        token = self._keys.sign(
            {
                "iss": self._tokens.issuer,
                "sub": device,
                "aud": DEVICE_AUDIENCE,
                "client_id": device,
                "iat": issued,
                "exp": issued + lifetime,
                "jti": str(uuid.uuid7()),
            },
            typ=ACCESS_TOKEN_TYPE,
        )
        log.info("device token issued", extra={"device": device})
        return DeviceToken(token, lifetime)

    async def _hold(self, device_id: UUID, named: bytes | None) -> None:
        """Hold the device for its home, unless its assertion names the registration that bound
        it, or none from a device that has never named it, or the cloud recorded none; keep
        what changes, the device held meanwhile, as a confirmation and a registration hold it.
        ``DeviceHeld`` if it is held; ``UnknownDevice`` if it was removed meanwhile."""
        async with self._store.transaction() as store:
            device = await store.hold_device(device_id)
            if device is None:
                raise UnknownDevice("no device holds this key")
            bond = holds.asked(device.bond, named)
            if bond != device.bond:
                await store.save_bond(device_id, bond)
        if not bond.held:
            return
        if not device.held:
            # What it named stays out of the logs, as the assertion does (SEC-5).
            log.info(
                "a device is held for its home",
                extra={"home": str(device.home_id), "device": str(device_id)},
            )
        raise DeviceHeld("it does not name the registration that bound it")

    def authenticate(self, access_token: str) -> TokenHolder:
        """The device that an access token from this endpoint speaks for, and when it was
        issued; ``Unauthenticated`` if it does not verify, or has expired."""
        try:
            claims = self._keys.verify(
                access_token,
                typ=ACCESS_TOKEN_TYPE,
                issuer=self._tokens.issuer,
                audience=DEVICE_AUDIENCE,
                leeway=self._tokens.leeway,
                require=_ACCESS_CLAIMS,
            )
        except TokenError as error:
            raise Unauthenticated(f"the access token is refused: {error}") from None
        device_id = identifier(claims["sub"])
        issued = claims["iat"]
        # The cloud signed these claims: anything else in them is another kind of token.
        if device_id is None or identifier(claims["client_id"]) != device_id:
            raise Unauthenticated("the access token names no device")
        if isinstance(issued, bool) or not isinstance(issued, int):
            raise Unauthenticated("the access token's iat is not a number of seconds")
        return TokenHolder(device_id, issued)


class Forgetting:
    """What the devices forget when the accounts say that a home, a person's place in it, or
    an account is gone (docs/decisions/0009-domain-events.md). Each handler is idempotent:
    forgetting what is gone does nothing."""

    def __init__(self, store: Store, hints: Hints, sessions: Sessions) -> None:
        self._store = store
        self._hints = hints
        self._sessions = sessions

    async def home_deleted(self, event: Event) -> None:
        """A deleted home's devices are revoked, and its challenges, first answers and the
        devices' sessions go. Their control channels end with bye revoked."""
        home_id = HomeDeleted.from_data(event.data).home_id
        async with self._store.transaction() as store:
            revoked = await store.forget_home(home_id)
        if revoked:
            log.info(
                "a deleted home's devices are revoked",
                extra={"home": str(home_id), "devices": len(revoked)},
            )
            await forget_sessions(self._sessions, revoked)
            await hint(self._hints, revoked)

    async def member_removed(self, event: Event) -> None:
        """What a person who left a home asked for there goes: their challenges and first
        answers. The devices they added are the home's, and stay. A profile asked for
        nothing."""
        removed = MemberRemoved.from_data(event.data)
        if removed.account_id is None:
            return
        async with self._store.transaction() as store:
            await store.forget_member(removed.home_id, removed.account_id)

    async def account_deleted(self, event: Event) -> None:
        """A deleted account's challenges and first answers go."""
        account_id = AccountDeleted.from_data(event.data).account_id
        async with self._store.transaction() as store:
            await store.forget_account(account_id)


def _log_registration(home_id: UUID, outcome: Outcome) -> None:
    about = {"home": str(home_id)}
    match outcome:
        case Registered(device=device, new=new):
            message = "device registered" if new else "device registered again"
            log.info(message, extra={**about, "device": str(device.device.id)})
        case DevicesError():
            log.info("device registration refused", extra={**about, "reason": str(outcome)})

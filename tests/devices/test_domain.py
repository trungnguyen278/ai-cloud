# SPDX-License-Identifier: MIT
"""The devices' rules, without I/O: where a registration's device stands, and what a
registration must be (platform/protocols/setup/README.md, The registration)."""

import dataclasses
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from device import Device, b64url_json
from forge import hs256, public_pem

from ai_cloud.devices.domain import assertion, holds, link
from ai_cloud.devices.domain.errors import AssertionInvalid, RegistrationInvalid
from ai_cloud.devices.domain.holds import Bond
from ai_cloud.devices.domain.model import (
    Binding,
    Carried,
    Choices,
    Description,
    Kept,
    UpdateReport,
    binding,
    challenge_hash,
    named_again,
    new_challenge,
    renamed,
)
from ai_cloud.devices.domain.model import Device as Registered
from ai_cloud.devices.domain.registration import challenge_of, verify
from ai_cloud.shared.jose import b64url
from ai_cloud.shared.protocols import platform_dir, protocol_schema
from ai_cloud.updates.domain.lowests import Lowests
from ai_cloud.updates.domain.versions import Version

SERVER = "https://cloud.example"
HOME = uuid.uuid7()
REGISTERED = datetime(2026, 11, 5, 9, 0, 3, tzinfo=UTC)


def example_registrations() -> list[tuple[str, str]]:
    """The registrations of the app API's example, with the challenge each answers."""
    example = json.loads(
        (platform_dir() / "app" / "examples" / "devices.json").read_text(encoding="utf-8")
    )
    found = []
    challenge = ""
    for message in example["messages"]:
        body = message.get("message", {})
        challenge = body.get("challenge", challenge)
        if "registration" in body:
            found.append((body["registration"], challenge))
    return found


def held(
    device_id: uuid.UUID, home_id: uuid.UUID = HOME, name: str | None = "Robot", version: int = 1
) -> Registered:
    return Registered(
        id=device_id,
        home_id=home_id,
        create_time=REGISTERED,
        description=None,
        name=name,
        version=version,
    )


def test_a_challenge_is_32_random_bytes_kept_as_its_hash() -> None:
    challenge = new_challenge()
    assert protocol_schema("app", "challenge").problem(challenge) is None
    assert new_challenge() != challenge
    assert challenge_hash(challenge) == hashlib.sha256(challenge.encode()).digest()


def test_where_a_registration_s_device_stands() -> None:
    device, other = uuid.uuid7(), uuid.uuid7()
    assert binding(HOME, None, None) is Binding.NEW
    # Already in the home, with its identifier and its key: it lost its state.
    assert binding(HOME, held(device), device) is Binding.SAME
    # In another home.
    assert binding(HOME, held(device, uuid.uuid7()), device) is Binding.TAKEN
    # Its identifier with another key, or none the cloud holds.
    assert binding(HOME, held(device), other) is Binding.TAKEN
    assert binding(HOME, held(device), None) is Binding.TAKEN
    # Its key, another device's.
    assert binding(HOME, None, other) is Binding.TAKEN


def test_a_device_s_name_and_its_etag() -> None:
    device = held(uuid.uuid7(), version=4)
    assert device.etag == 'W/"4"'
    # Renaming changes its version, and its ETag with it, whatever the name was.
    assert renamed(device, "Bi") == held(device.id, name="Bi", version=5)
    assert renamed(held(device.id, name=None), "Bi").name == "Bi"
    # Registered again into its home, it keeps the name it has, and takes the registration's
    # only if it has none: an app of 1.4 sends none.
    assert named_again(device, "Robot 2") is None
    assert named_again(device, None) is None
    assert named_again(held(device.id, name=None), None) is None
    taken = named_again(held(device.id, name=None, version=4), "Robot")
    assert taken == held(device.id, name="Robot", version=5)


def test_the_example_s_registrations_verify() -> None:
    registrations = example_registrations()
    assert len(registrations) == 6
    for registration, challenge in registrations:
        assert challenge_of(registration) == challenge
        verified = verify(registration, audience=SERVER)
        assert verified.device_id == uuid.UUID("4a4ce4bd-2853-43d8-98dc-3dc06daec6e5")
        # As the example says, its key's thumbprint.
        assert verified.key.thumbprint == "A9J9ACDRqGsoYjAJJK-upx23ibV7l4Bofp0C6uidqC8"
        assert set(verified.key.jwk) == {"kty", "crv", "x", "y"}


def test_a_registration_names_the_device_and_its_key() -> None:
    device = Device()
    verified = verify(device.registration(new_challenge(), SERVER), audience=SERVER)
    assert verified.device_id == device.id
    assert verified.key.thumbprint == device.thumbprint
    assert verified.key.jwk == device.jwk


def test_identifiers_compare_as_uuids_whatever_their_case() -> None:
    device = Device()
    claims = {"iss": str(device.id).upper(), "sub": str(device.id)}
    registration = device.registration(new_challenge(), SERVER, claims=claims)
    assert verify(registration, audience=SERVER).device_id == device.id


def test_a_registration_s_times_do_not_matter() -> None:
    # Before it first connects, the device's clock may not be set.
    device = Device()
    claims = {"exp": 1, "iat": 4_000_000_000, "nbf": 4_000_000_000}
    registration = device.registration(new_challenge(), SERVER, claims=claims)
    assert verify(registration, audience=SERVER).device_id == device.id


def test_a_registration_s_challenge_is_read_before_it_is_verified() -> None:
    device = Device()
    challenge = new_challenge()
    assert challenge_of(device.registration(challenge, SERVER, signer=Device().key)) == challenge


@pytest.mark.parametrize(
    "registration",
    [
        "not.a.jwt",
        "e30.e30.",  # no nonce
        "e30." + b64url_json({"nonce": 42}) + ".",
        "e30." + b64url_json({"nonce": "short"}) + ".",
        "e30." + b64url_json({"nonce": "\ud800" * 43}) + ".",
        "e30." + b64url_json({"nonce": "a/b+" * 11}) + ".",
    ],
    ids=["malformed", "none", "number", "short", "surrogates", "not-base64url"],
)
def test_a_registration_without_a_challenge_names_none(registration: str) -> None:
    assert challenge_of(registration) is None


# Claims that no side holds, which the cloud reads in no body (ai-platform's ADR-0014).
HELD_BY_NO_SIDE = [
    pytest.param({"extra": 10**400}, id="past a double"),
    pytest.param({"extra": "\ud800"}, id="surrogate"),
    pytest.param({"extra": "\u0000"}, id="nul"),
    pytest.param({"extra": json.loads("[" * 64 + "]" * 64)}, id="deep"),
]


@pytest.mark.parametrize("claims", HELD_BY_NO_SIDE)
def test_a_registration_s_claims_are_read_as_every_body_is(claims: dict[str, Any]) -> None:
    registration = Device().registration(new_challenge(), SERVER, claims=claims)
    assert challenge_of(registration) is None
    with pytest.raises(RegistrationInvalid, match=r"^malformed$"):
        verify(registration, audience=SERVER)


@pytest.mark.parametrize(
    "claims",
    [
        *HELD_BY_NO_SIDE,
        pytest.param({"exp": 10**400}, id="exp"),
        pytest.param({"iat": -(10**400)}, id="iat"),
    ],
)
def test_an_assertion_s_claims_are_read_as_every_body_is(claims: dict[str, Any]) -> None:
    device = Device()
    with pytest.raises(AssertionInvalid, match=r"^malformed$"):
        assertion.verify(
            device.assertion(SERVER, claims=claims),
            device.jwk,
            device.id,
            audience=SERVER,
            leeway=0,
        )


def test_an_assertion_says_who_until_when() -> None:
    device = Device()
    now = int(time.time())
    # As deep as every side reads, and more precise than a double holds.
    claims = {"exp": now + 60, "extra": json.loads("[" * 63 + "]" * 63), "count": 2**64 + 1}
    said = assertion.verify(
        device.assertion(SERVER, claims=claims), device.jwk, device.id, audience=SERVER, leeway=5
    )
    assert (said.device_id, said.expire_time) == (device.id, datetime.fromtimestamp(now + 60, UTC))


def test_an_assertion_names_a_registration_by_its_sha_256() -> None:
    device = Device()
    for named, kept in (({"registration": "r"}, holds.hashed("r")), ({}, None)):
        said = assertion.verify(
            device.assertion(SERVER, claims=named), device.jwk, device.id, audience=SERVER, leeway=0
        )
        assert said.registration == kept


@pytest.mark.parametrize("registration", ["", 7, None, ["r"]])
def test_an_assertion_s_registration_is_a_jti(registration: Any) -> None:
    device = Device()
    signed = device.assertion(SERVER, claims={"registration": registration})
    with pytest.raises(AssertionInvalid, match=r"^its registration is not a registration's jti$"):
        assertion.verify(signed, device.jwk, device.id, audience=SERVER, leeway=0)


def test_a_registration_s_jti_is_kept_as_its_sha_256() -> None:
    device = Device()
    signed = device.registration(new_challenge(), SERVER)
    assert verify(signed, audience=SERVER).jti == holds.hashed(device.registered)
    # A registration without one binds a device that is never held.
    for changes in ({"without": ("jti",)}, {"claims": {"jti": ""}}):
        assert verify(forged(**changes), audience=SERVER).jti is None


def test_what_the_cloud_keeps_of_a_jti_is_its_sha_256() -> None:
    assert holds.hashed("abc") == hashlib.sha256(b"abc").digest()
    # Any text that JSON carries, a lone surrogate too, which UTF-8 does not encode.
    assert holds.hashed(chr(0xD800)) == hashlib.sha256(bytes([0xED, 0xA0, 0x80])).digest()


# What two registrations' jtis are kept as.
A, B = holds.hashed("a"), holds.hashed("b")


@pytest.mark.parametrize(
    ("bond", "named", "after"),
    [
        # A binding with no jti recorded is never held.
        (Bond(None), A, Bond(None)),
        (Bond(None), None, Bond(None)),
        # Its registration: named from then on, with any hold lifted.
        (Bond(A), A, Bond(A, named=True)),
        (Bond(A, named=True, held=True, held_registration=B), A, Bond(A, named=True)),
        # None, from a device that has never named it, as a device of 3.16 does.
        (Bond(A), None, Bond(A)),
        (Bond(A, held=True, held_registration=B), None, Bond(A)),
        # Anything else holds it, and keeps what it named.
        (Bond(A, named=True), None, Bond(A, named=True, held=True)),
        (Bond(A), B, Bond(A, held=True, held_registration=B)),
        (Bond(A, named=True), B, Bond(A, named=True, held=True, held_registration=B)),
        (
            Bond(A, named=True, held=True, held_registration=B),
            None,
            Bond(A, named=True, held=True),
        ),
    ],
)
def test_what_an_assertion_s_registration_does_to_a_bond(
    bond: Bond, named: bytes | None, after: Bond
) -> None:
    assert holds.asked(bond, named) == after


@pytest.mark.parametrize(
    ("bond", "after"),
    [
        # Not held: it confirms nothing ahead.
        (Bond(A), Bond(A)),
        (Bond(A, named=True), Bond(A, named=True)),
        # What the latest held assertion named binds it.
        (Bond(A, named=True, held=True, held_registration=B), Bond(B, named=True)),
        # None: the registration that bound it, as one that it has never named.
        (Bond(A, named=True, held=True), Bond(A)),
    ],
)
def test_what_a_confirmation_does_to_a_bond(bond: Bond, after: Bond) -> None:
    assert holds.confirmed(bond) == after


def test_a_registration_binds_a_device_that_has_not_named_it() -> None:
    assert holds.bound(B) == Bond(B)
    assert holds.bound(None) == Bond(None)


def forged(**changes: Any) -> str:
    """A registration as a broken device, or someone else, would make it."""
    return Device().registration(new_challenge(), SERVER, **changes)


def jwk_with(**members: str) -> dict[str, str]:
    return {**Device().jwk, **members}


def off_curve() -> dict[str, str]:
    jwk = Device().jwk
    y = bytearray(jwk["y"].encode())
    y[0] = ord("A") if y[0] != ord("A") else ord("B")
    return {**jwk, "y": y.decode()}


@pytest.mark.parametrize(
    ("registration", "why"),
    [
        ("a.b.c", "malformed"),
        (forged(header={"typ": "JWT"}), "not a device's registration"),
        (forged(without=("typ",)), "not a device's registration"),
        (forged(without=("jwk",)), "its key"),
        (forged(header={"jwk": jwk_with(d=b64url(bytes(32)))}), "a private key"),
        (forged(header={"jwk": jwk_with(crv="P-384")}), "not a P-256 key"),
        (forged(header={"jwk": jwk_with(kty="RSA")}), "not a P-256 key"),
        (forged(header={"jwk": jwk_with(x="AA")}), "wrong size"),
        (forged(header={"jwk": jwk_with(x="")}), "wrong size"),
        (forged(header={"jwk": {k: v for k, v in Device().jwk.items() if k != "y"}}), "no coord"),
        (forged(header={"jwk": off_curve()}), "not a point of the curve"),
        (forged(header={"jwk": "a key"}), "not a P-256 key"),
        (forged(signer=Device().key), "bad signature"),
        (forged(claims={"aud": "https://elsewhere.example"}), "wrong audience"),
        (forged(claims={"aud": [SERVER]}), "wrong audience"),
        (forged(without=("aud",)), "no aud claim"),
        (forged(without=("iss",)), "no iss claim"),
        (forged(without=("sub",)), "no sub claim"),
        (forged(without=("nonce",)), "no nonce claim"),
        (forged(claims={"iss": str(uuid.uuid7())}), "iss and sub differ"),
        (forged(claims={"iss": "robot", "sub": "robot"}), "not identifiers"),
        (forged(claims={"iss": 7}), "not identifiers"),
        (
            forged(claims={"iss": "4a4ce4bd285343d898dc3dc06daec6e5"}),
            "not identifiers",
        ),
    ],
)
def test_what_a_registration_must_be(registration: str, why: str) -> None:
    with pytest.raises(RegistrationInvalid, match=why):
        verify(registration, audience=SERVER)


def test_no_other_algorithm_passes() -> None:
    device = Device()
    claims = {"iss": str(device.id), "sub": str(device.id), "aud": SERVER, "nonce": "x" * 43}
    header = {"typ": "device-registration+jwt", "jwk": device.jwk}
    # The algorithm confusion of RFC 8725, 2.1: the public key as an HMAC secret.
    confused = hs256(claims, public_pem(device.key), **header)
    with pytest.raises(RegistrationInvalid, match="wrong algorithm"):
        verify(confused, audience=SERVER)
    unsigned = f"{b64url_json({'alg': 'none', **header})}.{b64url_json(claims)}."
    with pytest.raises(RegistrationInvalid, match="wrong algorithm"):
        verify(unsigned, audience=SERVER)


def test_a_refusal_says_nothing_the_registration_holds() -> None:
    device = Device()
    challenge = new_challenge()
    registration = device.registration(challenge, SERVER, claims={"aud": "https://x.example"})
    with pytest.raises(RegistrationInvalid) as refused:
        verify(registration, audience=SERVER)
    for secret in (challenge, str(device.id), "x.example", device.jwk["x"]):
        assert secret not in str(refused.value)


def test_an_error_s_message_is_as_long_as_the_cloud_link_allows() -> None:
    error = link.error(7, link.Code.INTERNAL, "x" * 2000)
    assert error == {"type": "error", "reply_to": 7, "code": "internal", "message": "x" * 1024}
    assert protocol_schema("cloud", "error").problem(error) is None


@pytest.mark.parametrize(
    ("known", "told"), [(12, 12), (24 * 3600, 24 * 3600), (25 * 3600, 24 * 3600)]
)
def test_an_error_has_a_device_wait_a_day_at_most(known: int, told: int) -> None:
    """The cloud link's longest wait: the day of the budget on which clocks go back has 25
    hours (tests/conversation/test_metering.py), and a device drops an error that breaks the
    protocol."""
    error = link.error(7, link.Code.LIMIT_REACHED, "no room", known)
    assert error["retry_after"] == told
    assert protocol_schema("cloud", "error").problem(error) is None


def test_a_bye_s_message_is_as_long_as_the_cloud_link_allows() -> None:
    bye = link.bye(link.Bye.INVALID_MESSAGE, "x" * 2000)
    assert bye == {"type": "bye", "reason": "invalid_message", "message": "x" * 256}
    assert protocol_schema("cloud", "bye").problem(bye) is None
    assert link.bye(link.Bye.NO_HELLO) == {"type": "bye", "reason": "no_hello"}


ROBOT = Description("robot", "concept-v0", "0.4.0")


@pytest.mark.parametrize(
    ("spoken", "lowests", "required"),
    [
        pytest.param((link.MAJOR, link.MINOR), Lowests({}, {}), False, id="no lowest"),
        pytest.param((link.MAJOR - 1, 99), Lowests({}, {}), True, id="an older major"),
        pytest.param((link.MAJOR, 7), Lowests({link.MAJOR: 8}, {}), True, id="an older minor"),
        pytest.param((link.MAJOR, 8), Lowests({link.MAJOR: 8}, {}), False, id="the lowest minor"),
        pytest.param(
            (link.MAJOR, link.MINOR),
            Lowests({}, {("robot", "concept-v0"): Version(0, 4, 1)}),
            True,
            id="an older software",
        ),
        pytest.param(
            None,
            Lowests({link.MAJOR: link.MINOR + 1}, {("robot", "concept-v0"): Version(0, 4, 0)}),
            False,
            id="a hello before 3.8, by its software alone",
        ),
        pytest.param(
            None,
            Lowests({}, {("robot", "concept-v0"): Version(0, 5, 0)}),
            True,
            id="a hello before 3.8, below the lowest software",
        ),
    ],
)
def test_a_device_must_update_when_the_cloud_would_refuse_its_latest_hello(
    spoken: tuple[int, int] | None, lowests: Lowests, required: bool
) -> None:
    assert link.required(lowests, spoken, ROBOT) is required


def test_an_update_report_is_written_with_every_field_that_it_was_given() -> None:
    # False and 0 are given, as None is not.
    given = {
        "channel": "beta",
        "automatic": False,
        "available": "0.5.0",
        "install": {"version": "0.5.0", "state": "downloading", "progress": 0},
    }
    assert UpdateReport.read(given).fields() == given
    failed = {"install": {"version": "0.5.0", "state": "failed", "error": "no_space"}}
    assert UpdateReport.read(failed).fields() == failed
    assert UpdateReport.read({}).fields() == {}


def test_an_update_report_s_defaults_are_the_cloud_s_to_read_only() -> None:
    given = {"channel": "stable", "automatic": True}
    report = UpdateReport.read({**given, "defaults": ["automatic", "phase"]})
    assert report.fields() == given
    assert report.chosen() == Choices("stable", None)
    # One read back from the registry names none.
    assert UpdateReport.read(report.fields()).defaults == frozenset()


def test_an_install_s_progress_is_kept_in_whole_percent() -> None:
    # $defs/install's integer, which JSON Schema also reads in 42.0.
    report = UpdateReport.read(
        {"install": {"version": "0.5.0", "state": "downloading", "progress": 42.0}}
    )
    assert json.dumps(report.fields()["install"]) == (
        '{"version": "0.5.0", "state": "downloading", "progress": 42}'
    )


# Its latest hello is of a later version than any session: the session's decides (the app
# API 1.23, Reading a home's devices).
LATER = (link.MAJOR + 1, 0)


@pytest.mark.parametrize(
    ("session", "drop_in", "takes"),
    [
        pytest.param((3, link.DROP_IN_MINOR), False, True, id="3.15"),
        pytest.param((link.MAJOR + 1, 0), True, True, id="a later major"),
        pytest.param((3, link.DROP_IN_MINOR), None, False, id="no drop_in"),
        pytest.param((3, link.DROP_IN_MINOR - 1), False, False, id="3.14"),
        pytest.param(None, False, False, id="no session"),
    ],
)
def test_a_device_takes_drop_ins_once_a_session_of_3_15_carries_its_setting(
    session: tuple[int, int] | None, drop_in: bool | None, takes: bool
) -> None:
    now = datetime.now(UTC)
    device = Registered(uuid.uuid7(), uuid.uuid7(), now, None, None, 1, LATER, session)
    device = dataclasses.replace(device, drop_in=drop_in)
    assert link.takes_drop_ins(device) is takes


@pytest.mark.parametrize(
    ("session", "setup", "opens"),
    [
        pytest.param((3, link.SETUP_MINOR), False, True, id="3.16"),
        pytest.param((3, link.SETUP_MINOR), True, True, id="3.16, open"),
        pytest.param((link.MAJOR + 1, 0), False, True, id="a later major"),
        pytest.param((3, link.SETUP_MINOR), None, False, id="no setup"),
        pytest.param((3, link.SETUP_MINOR - 1), False, False, id="3.15"),
        pytest.param(None, False, False, id="no session"),
    ],
)
def test_a_device_opens_set_up_on_request_once_a_session_of_3_16_carries_its_setup(
    session: tuple[int, int] | None, setup: bool | None, opens: bool
) -> None:
    now = datetime.now(UTC)
    device = Registered(uuid.uuid7(), uuid.uuid7(), now, None, None, 1, LATER, session)
    device = dataclasses.replace(device, setup=setup)
    assert link.opens_setup(device) is opens


@pytest.mark.parametrize(
    ("minor", "carries"),
    [
        pytest.param(link.UPDATE_MINOR - 1, Carried(False, False, False), id="3.7"),
        pytest.param(link.UPDATE_MINOR, Carried(True, False, False), id="3.8"),
        pytest.param(link.DROP_IN_MINOR - 1, Carried(True, False, False), id="3.14"),
        pytest.param(link.DROP_IN_MINOR, Carried(True, True, False), id="3.15"),
        pytest.param(link.SETUP_MINOR, Carried(True, True, True), id="3.16"),
    ],
)
def test_a_session_carries_each_report_from_the_minor_whose_device_changed_does(
    minor: int, carries: Carried
) -> None:
    assert link.carried(minor) == carries


@pytest.mark.parametrize(
    ("required", "given"),
    [
        pytest.param(False, (3, link.UPDATE_MINOR), id="its session's"),
        pytest.param(True, (3, link.SETUP_MINOR), id="while required, its hello's"),
    ],
)
def test_the_app_api_gives_a_device_s_update_by_its_session_or_while_required_its_hello(
    required: bool, given: tuple[int, int]
) -> None:
    now = datetime.now(UTC)
    device = Registered(
        uuid.uuid7(),
        uuid.uuid7(),
        now,
        None,
        None,
        1,
        (3, link.SETUP_MINOR),
        (3, link.UPDATE_MINOR),
    )
    assert link.given_by(device, required) == given


# A device's report of its updates, as one of 3.9 or later gives it, and what a version of 3.8
# gives of it: no channels, and no install's waiting_for (the app API 1.23, Reading a home's
# devices: update).
REPORTED = {
    "channel": "stable",
    "channels": ["stable", "beta"],
    "automatic": True,
    "available": "0.8.0",
    "install": {"version": "0.8.0", "state": "waiting", "waiting_for": "idle", "progress": 0},
}
OF_3_8 = {
    "channel": "stable",
    "automatic": True,
    "available": "0.8.0",
    "install": {"version": "0.8.0", "state": "waiting", "progress": 0},
}


@pytest.mark.parametrize(
    ("given", "report", "gives"),
    [
        pytest.param((3, link.CHANNELS_MINOR), REPORTED, REPORTED, id="3.9"),
        pytest.param((link.MAJOR + 1, 0), REPORTED, REPORTED, id="a later major"),
        pytest.param((3, link.UPDATE_MINOR), REPORTED, OF_3_8, id="3.8"),
        pytest.param((3, link.UPDATE_MINOR), {"channels": ["stable"]}, {}, id="3.8, no install"),
        pytest.param((3, link.UPDATE_MINOR - 1), REPORTED, None, id="3.7"),
        pytest.param(None, REPORTED, None, id="no version"),
        pytest.param((3, link.CHANNELS_MINOR), None, None, id="no report"),
    ],
)
def test_the_app_api_gives_update_fields_from_3_8_and_channels_and_waits_from_3_9(
    given: tuple[int, int] | None,
    report: dict[str, Any] | None,
    gives: dict[str, Any] | None,
) -> None:
    reported = None if report is None else UpdateReport.read(report)
    assert link.given_update(reported, given) == gives


@pytest.mark.parametrize(
    ("given", "reports", "takes"),
    [
        pytest.param((3, link.CHANNELS_MINOR), True, True, id="3.9"),
        pytest.param((link.MAJOR + 1, 0), True, True, id="a later major"),
        pytest.param((3, link.CHANNELS_MINOR), False, False, id="no update"),
        pytest.param((3, link.CHANNELS_MINOR - 1), True, False, id="3.8"),
        pytest.param(None, True, False, id="none"),
    ],
)
def test_a_device_takes_update_requests_by_a_version_of_3_9_when_it_reports_its_updates(
    given: tuple[int, int] | None, reports: bool, takes: bool
) -> None:
    now = datetime.now(UTC)
    device = Registered(uuid.uuid7(), uuid.uuid7(), now, None, None, 1)
    device = dataclasses.replace(device, update=UpdateReport.read({}) if reports else None)
    assert link.takes_requests(device, given) is takes


@pytest.mark.parametrize(
    ("allowed", "privacy"),
    [
        pytest.param(("informational", "privacy"), True, id="allowed"),
        pytest.param(("informational",), False, id="not allowed"),
        pytest.param(None, False, id="never reported"),
    ],
)
def test_a_device_s_privacy_class_is_allowed_as_it_last_reported(
    allowed: tuple[str, ...] | None, privacy: bool
) -> None:
    now = datetime.now(UTC)
    device = Registered(uuid.uuid7(), uuid.uuid7(), now, None, None, 1, allowed_classes=allowed)
    assert device.privacy_allowed is privacy


@pytest.mark.parametrize("minor", [link.DROP_IN_MINOR, link.SETUP_MINOR])
def test_the_cloud_gives_back_the_update_s_choices_and_no_drop_in_setting(minor: int) -> None:
    # The cloud link 3.18 took it out: a device's Drop In is its own (ai-platform's ADR-0035).
    kept = Kept(Choices("beta", None))
    said = link.cloud_hello(
        uuid.uuid7(), minor, datetime.now(UTC), 20, choices=kept, conversations=True
    )
    assert said["choices"] == {"update": {"channel": "beta"}}

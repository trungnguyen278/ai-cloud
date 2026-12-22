# SPDX-License-Identifier: MIT
"""The accounts' table of the configuration, ``[accounts]`` (the app API's Settings)."""

from typing import Annotated, Self

from pydantic import AfterValidator, Field, model_validator

from ai_cloud.shared.config import Address, Settings
from ai_cloud.shared.jose import JwksSettings
from ai_cloud.shared.languages import SHORTEST_LIMIT
from ai_cloud.shared.protocols import protocol_schema
from ai_cloud.shared.rates import AddressRateSettings, RateSettings

# Bounds the app API sets on what the cloud answers (platform/protocols/app/schema.json).
_NONCE_RESPONSE_MAX = 3600  # $defs/nonce_response, expires_in
_TOKEN_RESPONSE_MAX = 86400  # $defs/token_response, expires_in
_JOIN_URL_MAX = 2048  # $defs/invitation, join_url
_INVITATION_CODE_LENGTH = 43  # $defs/invitation_code
# The longest address of the public pages whose invitations' links stay within it: a link adds
# the page's path and the code to it (the domain's join_url, which the settings, beside the
# domain, do not import; tests/accounts/test_join.py checks the sum).
_PAGES_ADDRESS_MAX = _JOIN_URL_MAX - len("/join#") - _INVITATION_CODE_LENGTH

Text = Annotated[str, Field(min_length=1)]
StorePage = Annotated[str, Field(pattern=r"^(https://\S+)?$")]
# The app's identifier, which is its Android package, its iOS bundle identifier and the scheme of
# its own links (ai-platform's ADR-0022, decision 4): what each of them takes. Android's: two
# segments or more, each starting with a letter, of letters, digits and _ ("Configure the app
# module", developer.android.com); Apple's: letters, digits, - and . (CFBundleIdentifier,
# developer.apple.com); a scheme's: a letter, then letters, digits, +, - and ., written in
# lowercase (RFC 3986, 3.1). All read 2026-12-22.
AppId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(\.[a-z][a-z0-9]*)+$")]
# The SHA-256 of an app's signing certificate, as Google's statement lists write it: 32 bytes in
# hexadecimal, in capitals, with colons ("Configure website associations and dynamic rules",
# developer.android.com, read 2026-12-22).
Fingerprint = Annotated[str, Field(pattern=r"^[0-9A-F]{2}(:[0-9A-F]{2}){31}$")]


def _name(value: str) -> str:
    if protocol_schema("app", "name").problem(value) is not None:
        raise ValueError("breaks the rules of a name (the app API's Names)")
    return value


# A name that people see, which follows the rules of every name (the app API's Names).
Name = Annotated[str, AfterValidator(_name)]


class GoogleSettings(Settings):
    # The project's Google client IDs that an ID token may be issued to (its aud). With
    # none, nobody signs in with Google.
    client_ids: list[Text]


class DevelopmentSettings(Settings):
    # Whether the development provider signs test people in, without Google or Apple
    # (the app API's Development). Anyone who reaches the api can then sign in as anyone
    # they like: never in production.
    enabled: bool
    # The issuer of its ID tokens.
    issuer: Text
    # The client its ID tokens are for: one of the accounts' client_ids.
    client_id: Text
    # Seconds its ID tokens are valid.
    id_token_lifetime: Annotated[int, Field(ge=1)]


class JoinSettings(Settings):
    # The address of the cloud's public pages, the only name that serves /join and the two files
    # that open the app, and that each invitation's link starts with (ai-platform's ADR-0022,
    # decision 3).
    address: Annotated[Address, Field(max_length=_PAGES_ADDRESS_MAX)]
    # The app's name, as people see it on their phone.
    app_name: Name
    # The app's identifier: the page's button opens <app_id>://join#<code>.
    app_id: AppId
    # What the two files name, so that a phone opens the app on an invitation's link without a
    # page: the SHA-256 of each certificate that signs the Android app, and the Apple team that
    # signs the iOS app (Apple's "Application Identifier Prefix"), "the 10-character Team ID" of
    # Apple's "Creating a client secret" (read 2026-12-22). Without them, the cloud serves
    # neither file.
    android_fingerprints: list[Fingerprint]
    apple_team: Annotated[str, Field(pattern=r"^([A-Z0-9]{10})?$")]
    # The app's pages in the stores, as https:// addresses; "" where it is not in that store.
    google_play: StorePage
    app_store: StorePage
    # How many of the languages that a request prefers are read (SEC-15).
    max_languages: Annotated[int, Field(ge=1)]
    # How long a tag of theirs may be, in characters: a longer one is skipped (SEC-15). RFC 5646,
    # 4.4.1, asks that a limit let 35 through.
    max_language_length: Annotated[int, Field(ge=SHORTEST_LIMIT)]


class AccountsSweeps(Settings):
    # Seconds between two of each of the worker's sweeps (docs/decisions/0016-sweeps.md).
    #
    # Of the sessions left unused for refresh_idle, which a sign-in ends too, but only its
    # own account's.
    idle_sessions: Annotated[float, Field(gt=0)]
    # Of the invitations past their time, which a new invitation forgets too, but only its
    # own home's.
    expired_invitations: Annotated[float, Field(gt=0)]
    # Of the first answers to requests with an Idempotency-Key, once older than the
    # app API's idempotency_retention.
    first_answers: Annotated[float, Field(gt=0)]


class AccountsSettings(Settings):
    # The OAuth client IDs of the apps that may sign in (the app API's client_id).
    client_ids: Annotated[list[Text], Field(min_length=1)]
    # Seconds a nonce stays valid (nonce_lifetime).
    nonce_lifetime: Annotated[int, Field(ge=1, le=_NONCE_RESPONSE_MAX)]
    # Seconds an access token is valid (access_lifetime).
    access_lifetime: Annotated[int, Field(ge=1, le=_TOKEN_RESPONSE_MAX)]
    # Seconds a session lasts unused (refresh_idle).
    refresh_idle: Annotated[int, Field(ge=1)]
    # Seconds after its first use within which a refresh token refreshes again, while its
    # replacement is unused (refresh_reuse): 0 allows no retry.
    refresh_reuse: Annotated[int, Field(ge=0)]
    # Seconds since it was issued within which an ID token may delete its account or a
    # home, hand a home over, or link or remove an identity (recent_sign_in).
    recent_sign_in: Annotated[int, Field(ge=1)]
    # How many homes an account may be in (homes_per_account).
    homes_per_account: Annotated[int, Field(ge=1)]
    # How many people a home may have, profiles included (members_per_home).
    members_per_home: Annotated[int, Field(ge=1)]
    # Seconds an invitation's code is valid (invitation_lifetime).
    invitation_lifetime: Annotated[int, Field(ge=1)]
    # How many open invitations a home may have (invitations_per_home).
    invitations_per_home: Annotated[int, Field(ge=1)]
    # How many invitation codes an account may try (invitation_rate).
    invitation_rate: RateSettings
    # How many nonces an address gets (nonce_rate).
    nonce_rate: AddressRateSettings
    # Fetching the providers' published keys.
    jwks: JwksSettings
    google: GoogleSettings
    # The page that an invitation's link opens.
    join: JoinSettings
    development: DevelopmentSettings
    # What the worker sweeps away once it is past its time.
    sweeps: AccountsSweeps

    @model_validator(mode="after")
    def _development_client_is_known(self) -> Self:
        if self.development.client_id not in self.client_ids:
            raise ValueError("development.client_id must be one of client_ids")
        return self

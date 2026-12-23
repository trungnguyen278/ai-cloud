# SPDX-License-Identifier: MIT
"""``/join`` as the api answers it: its texts in each language, its addresses from the
configuration, and the headers that keep an invitation to its browser (the app API, Invitations);
and the two files that open the app on its links (ADR-0022, decision 3). What the page does in a
browser is in test_join_browser.py."""

import json
import re
from base64 import b64encode
from collections.abc import Callable
from hashlib import sha256
from html import unescape
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from jinja2 import UndefinedError
from rooms import KEYS as LIVEKIT_KEYS

from ai_cloud.accounts.domain.model import join_url, new_invitation_code
from ai_cloud.accounts.routes.join import _PAGES, APPLE_PATH, ASSET_LINKS_PATH
from ai_cloud.entry.api import ApiSecrets, create_app
from ai_cloud.shared.catalog import Catalogs, read_catalogs
from ai_cloud.shared.config import ConfigError
from ai_cloud.shared.jose import SigningKeys
from ai_cloud.shared.protocols import platform_dir

ISOLATES = re.compile(r"[\u2066-\u2069]")
PLAY = "https://play.google.com/store/apps/details?id=io.example.app&hl=vi"
APPLE = "https://apps.apple.com/app/id123456789"
# Google's and Apple's own examples' (developer.android.com/training/app-links/configure-assetlinks,
# developer.apple.com/documentation/xcode/supporting-associated-domains), read on 2026-12-22.
FINGERPRINT = (
    "14:6D:E9:83:C5:73:06:50:D8:EE:B9:95:2F:34:FC:64:"
    "16:A0:83:42:E6:1D:BE:A8:8A:04:96:B2:3F:CF:44:E5"
)
TEAM = "ABCDE12345"

type Client = Callable[..., TestClient]


@pytest.fixture
def client(make_settings: Any, jwk_set: Callable[[int], str]) -> Client:
    """The api, with changes to the page's settings. Its connections open as they are first used:
    the page reaches neither PostgreSQL nor Redis."""
    secrets = ApiSecrets(
        "postgresql://cloud@127.0.0.1:1/cloud",
        "redis://127.0.0.1:1/0",
        SigningKeys.from_jwk_set(jwk_set(1)),
        LIVEKIT_KEYS,
    )

    def made(catalogs: Catalogs | None = None, **join: Any) -> TestClient:
        settings = make_settings(accounts={"join": {"app_name": "Example", **join}})
        app = create_app(settings, secrets, catalogs or read_catalogs())
        # At the address of the public pages, their one name (ADR-0022, decision 2).
        return TestClient(app, base_url=settings.accounts.join.address)

    return made


def opened(client: TestClient, languages: str | None = None) -> httpx2.Response:
    headers = {} if languages is None else {"Accept-Language": languages}
    response = client.get("/join", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    return response


def words(response: httpx2.Response) -> str:
    """What the page's body says, without its tags, its script and the isolating marks."""
    body = re.search(r"<body>(.*)<script>", response.text, re.DOTALL)
    assert body is not None
    return " ".join(unescape(ISOLATES.sub("", re.sub(r"<[^>]+>", " ", body[1]))).split())


@pytest.mark.parametrize(
    ("languages", "language", "title", "says"),
    [
        (
            "vi-VN,vi;q=0.9,en;q=0.8",
            "vi",
            "Bạn có một lời mời",
            [
                "Hãy mở lời mời trong Example để xem bạn được mời vào nhà nào, và tham gia.",
                "Mở Example",
                "Bạn chưa có Example? Hãy hỏi người mời bạn cách cài đặt",
                "Đường liên kết này không có lời mời",
            ],
        ),
        (
            "en-GB,en;q=0.9,vi;q=0.8",
            "en",
            "You have an invitation",
            [
                "Open it in Example to see which home it is for, and to join it.",
                "Open Example",
                "Don't have Example yet? Ask the person who invited you how to get it",
                "This link has no invitation",
            ],
        ),
        ("en;q=0.5, vi", "vi", "Bạn có một lời mời", []),  # by weight, not by order
        ("vi;q=0", "en", "You have an invitation", []),
        ("fr-FR,fr;q=0.9", "en", "You have an invitation", []),
        (None, "en", "You have an invitation", []),
    ],
)
def test_the_page_comes_in_the_language_the_browser_asks_for(
    client: Client, languages: str | None, language: str, title: str, says: list[str]
) -> None:
    response = opened(client(), languages)
    assert f'<html lang="{language}">' in response.text
    assert f"<title>{title}</title>" in response.text
    said = words(response)
    assert said.startswith(title)
    for text in says:
        assert text in said
    assert "Accept-Language" in response.headers["vary"]


def test_as_many_languages_are_read_as_the_configuration_says(client: Client) -> None:
    asked = "fr,de,vi"
    assert '<html lang="vi">' in opened(client(max_languages=3), asked).text
    assert '<html lang="en">' in opened(client(max_languages=2), asked).text
    two_fields = [("Accept-Language", "fr"), ("Accept-Language", "vi")]
    assert '<html lang="vi">' in client().get("/join", headers=two_fields).text


def test_as_long_a_language_is_read_as_the_configuration_says(client: Client) -> None:
    asked = "vi-Latn-VN-variant1-variant2-abcdefg"
    assert len(asked) == 36
    assert '<html lang="vi">' in opened(client(max_language_length=36), asked).text
    assert '<html lang="en">' in opened(client(max_language_length=35), asked).text


def test_the_stores_are_the_configuration_s(client: Client) -> None:
    def links(response: httpx2.Response) -> list[tuple[str, str]]:
        found = re.findall(r'<a href="([^"]*)">([^<]*)</a>', response.text)
        return [(unescape(address), text) for address, text in found]

    neither = opened(client())
    assert links(neither) == []
    assert "Ask the person who invited you how to get it" in words(neither)

    both = opened(client(google_play=PLAY, app_store=APPLE), "vi")
    assert links(both) == [(PLAY, "Google Play"), (APPLE, "App Store")]
    assert "Bạn chưa có Example? Hãy cài đặt, rồi mở lại đường liên kết mời." in words(both)
    assert "hỏi người mời bạn" not in words(both)

    one = opened(client(app_store=APPLE))
    assert links(one) == [(APPLE, "App Store")]
    assert "Don't have Example yet? Install it, then open the invitation's link again." in words(
        one
    )


def test_every_value_is_escaped(client: Client) -> None:
    hostile = "<script>alert(1)</script>\"'&"
    catalogs = {"en": {**read_catalogs()["en"], "accounts.join.lead": "<b>{$app}"}}
    page = opened(client(catalogs, app_name=hostile, google_play='https://a/"><b>')).text
    assert page.count("<script>") == 1
    assert "<b>" not in page
    assert ISOLATES.sub("", page).count("&lt;script&gt;alert(1)&lt;/script&gt;&#34;&#39;&amp;") == 3
    assert 'href="https://a/&#34;&gt;&lt;b&gt;"' in page


def test_the_button_opens_the_app_by_its_scheme(client: Client) -> None:
    # Its identifier, as ADR-0022's decision 4 has it.
    assert 'data-app-link="com.example.app://join"' in opened(client(app_id="com.example.app")).text


def test_a_value_that_is_missing_fails() -> None:
    with pytest.raises(UndefinedError):
        _PAGES.from_string("{{ missing }}").render()


def test_nothing_loads_and_nothing_is_kept(client: Client) -> None:
    response = opened(client(google_play=PLAY))

    def source(tag: str) -> str:
        [part] = re.findall(f"<{tag}>(.*?)</{tag}>", response.text, re.DOTALL)
        return f"'sha256-{b64encode(sha256(part.encode()).digest()).decode()}'"

    directives = dict(
        directive.split(" ", 1)
        for directive in response.headers["content-security-policy"].split("; ")
    )
    assert directives == {
        "default-src": "'none'",
        "script-src": source("script"),
        "style-src": source("style"),
        "base-uri": "'none'",
        "form-action": "'none'",
        "frame-ancestors": "'none'",
    }
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers


def test_head_answers_as_get_without_the_page(client: Client) -> None:
    api = client()
    got, head = api.get("/join"), api.head("/join")
    assert head.status_code == 200
    assert head.headers == got.headers
    assert api.post("/join").status_code == 405


@pytest.mark.parametrize(
    "join",
    [
        {"app_name": ""},
        {"app_name": "AI\u202e App"},
        {"app_name": "\u200b\u3000"},
        {"address": "https://cloud.example/"},
        {"address": "https://cloud.example/join"},
        # A name that no request's Host can give (shared/hostnames.py).
        {"address": "https://my_cloud.example"},
        {"address": "https://" + "a" * 1992},
        {"app_id": ""},
        {"app_id": "app"},
        {"app_id": "Com.example.app"},
        {"app_id": "com.example.my-app"},
        {"app_id": "com.example.my_app"},
        {"app_id": "com.1example.app"},
        {"app_id": "com..app"},
        {"android_fingerprints": [FINGERPRINT.lower()]},
        {"android_fingerprints": [FINGERPRINT[3:]]},
        {"android_fingerprints": [FINGERPRINT.replace(":", "")]},
        {"apple_team": "abcde12345"},
        {"apple_team": "ABCDE-12345"},
        {"apple_team": "ABCDE1234"},
        {"apple_team": "ABCDE123456"},
        {"google_play": "http://play.google.com/"},
        {"app_store": "javascript:alert(1)"},
        {"app_store": "https://"},
        {"max_languages": 0},
        {"max_language_length": 34},
    ],
)
def test_the_configuration_is_checked(make_settings: Any, join: dict[str, Any]) -> None:
    [name] = join
    # An item of a list by its index.
    with pytest.raises(ConfigError, match=re.escape(f"accounts.join.{name}") + r"(\.0)?: "):
        make_settings(accounts={"join": join})


def test_the_longest_address_makes_the_longest_link(make_settings: Any) -> None:
    schema = json.loads((platform_dir() / "app" / "schema.json").read_text(encoding="utf-8"))
    longest = "https://" + "a" * 1991
    assert make_settings(accounts={"join": {"address": longest}}).accounts.join.address == longest
    link = join_url(longest, new_invitation_code())
    assert len(link) == schema["$defs"]["invitation"]["properties"]["join_url"]["maxLength"]


def test_the_files_name_no_app_until_the_deployment_does(client: Client) -> None:
    api = client()
    for path in (ASSET_LINKS_PATH, APPLE_PATH):
        assert api.get(path).status_code == 404


def test_android_s_file_names_the_app_and_its_certificates(client: Client) -> None:
    other = FINGERPRINT.replace("14", "41", 1)
    api = client(app_id="com.example.app", android_fingerprints=[FINGERPRINT, other])
    response = api.get(ASSET_LINKS_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == [
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": "com.example.app",
                "sha256_cert_fingerprints": [FINGERPRINT, other],
            },
        }
    ]
    assert api.get(APPLE_PATH).status_code == 404
    assert api.head(ASSET_LINKS_PATH).status_code == 200


def test_apple_s_file_names_the_app_and_the_page_alone(client: Client) -> None:
    api = client(app_id="com.example.app", apple_team=TEAM)
    response = api.get(APPLE_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "applinks": {
            "details": [{"appIDs": [f"{TEAM}.com.example.app"], "components": [{"/": "/join"}]}]
        }
    }
    assert api.get(ASSET_LINKS_PATH).status_code == 404


def test_the_script_knows_a_code_as_the_protocol_does(client: Client) -> None:
    schema = json.loads((platform_dir() / "app" / "schema.json").read_text(encoding="utf-8"))
    pattern = schema["$defs"]["invitation_code"]["pattern"]
    assert f"const CODE = /{pattern.replace('^', '^#', 1)}/;" in opened(client()).text

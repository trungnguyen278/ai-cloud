# SPDX-License-Identifier: MIT
"""``/join``, the page that an invitation's link opens in a browser: how to open it in the app, or
how to get the app (the app API, Invitations; ai-platform's ADR-0009, decision 3). And the two files
that let a phone open the app on that link instead, without the page (ADR-0022, decision 3).

The invitation's code is the link's fragment, which a browser sends to nobody. So the page says
nothing of the home or of whether the invitation still holds, which the app asks the cloud; and its
own script, the only one that may run there, hands the code to the app and to nothing else.
"""

from base64 import b64encode
from hashlib import sha256
from typing import Any

from fastapi import APIRouter
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup

from ai_cloud.accounts.domain.model import JOIN_PATH
from ai_cloud.accounts.settings import JoinSettings
from ai_cloud.shared.catalog import Catalog, Catalogs
from ai_cloud.shared.languages import accepted_languages

# Every value is escaped as it goes into a page, and one that is missing fails.
_PAGES = Environment(
    loader=PackageLoader("ai_cloud.accounts.routes", "pages"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _part(name: str) -> tuple[Markup, str]:
    """A script or a style of ours, to write into a page as it is, and the source that lets a
    browser take that text and no other (CSP Level 3, hash-source)."""
    assert _PAGES.loader is not None
    text, _, _ = _PAGES.loader.get_source(_PAGES, name)
    return Markup(text), f"'sha256-{b64encode(sha256(text.encode()).digest()).decode()}'"


# Where each platform reads what opens the app, and its words, as of 2026-12-22: Google's Digital
# Asset Links ("Configure website associations and dynamic rules", developer.android.com) and
# Apple's universal links ("Supporting associated domains", and the applinks entry's components,
# developer.apple.com). Both are fetched over HTTPS with no redirect; Google asks for
# application/json, and Apple names no type.
ASSET_LINKS_PATH = "/.well-known/assetlinks.json"
APPLE_PATH = "/.well-known/apple-app-site-association"
_HANDLE_ALL_URLS = "delegate_permission/common.handle_all_urls"


def asset_links(settings: JoinSettings) -> list[dict[str, Any]] | None:
    """The statement that lets Android open the app on the page's links; ``None`` without the
    certificates that sign it."""
    if not settings.android_fingerprints:
        return None
    target = {
        "namespace": "android_app",
        "package_name": settings.app_id,
        "sha256_cert_fingerprints": settings.android_fingerprints,
    }
    return [{"relation": [_HANDLE_ALL_URLS], "target": target}]


def apple_association(settings: JoinSettings) -> dict[str, Any] | None:
    """What lets iOS open the app on the page's links, and on no other path of the name; ``None``
    without the team that signs it."""
    if not settings.apple_team:
        return None
    app = f"{settings.apple_team}.{settings.app_id}"
    return {"applinks": {"details": [{"appIDs": [app], "components": [{"/": JOIN_PATH}]}]}}


def join_routes(settings: JoinSettings, catalogs: Catalogs) -> APIRouter:
    """The page, in the language that each request prefers, and the files that name the app."""
    page = _PAGES.get_template("join.html")
    script, script_source = _part("join.js")
    style, style_source = _part("join.css")
    # As OWASP's cheat sheets on HTTP headers and on Content Security Policy have them for a page
    # with something to keep (read 2026-12-15).
    headers = {
        # Nothing loads but the two parts above, and no other page shows this one in a frame.
        "Content-Security-Policy": (
            f"default-src 'none'; script-src {script_source}; style-src {style_source}; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        # An invitation is for one person: no search engine lists its page, and no cache keeps it.
        "X-Robots-Tag": "noindex, nofollow",
        "Cache-Control": "no-store",
        "Vary": "Accept-Language",
    }
    stores = {"google_play": settings.google_play, "app_store": settings.app_store}

    async def join(request: Request) -> Response:
        asked = request.headers.getlist("accept-language")
        catalog = Catalog(
            catalogs,
            accepted_languages(
                asked, most=settings.max_languages, longest=settings.max_language_length
            ),
        )
        body = page.render(
            language=catalog.languages[0],
            text=catalog.text,
            app=settings.app_name,
            app_link=f"{settings.app_id}://join",
            stores={store: address for store, address in stores.items() if address},
            script=script,
            style=style,
        )
        return HTMLResponse(body, headers=headers)

    routes = APIRouter()
    # Starlette's own routes, which answer HEAD as well as GET (RFC 9110, 9.1), as FastAPI's do not.
    routes.add_route(JOIN_PATH, join)
    for path, content in (
        (ASSET_LINKS_PATH, asset_links(settings)),
        (APPLE_PATH, apple_association(settings)),
    ):
        if content is not None:
            routes.add_route(path, _file(content))
    return routes


def _file(content: Any) -> Any:
    """A route that answers ``content``, as JSON."""

    async def file(_: Request) -> Response:
        return JSONResponse(content)

    return file

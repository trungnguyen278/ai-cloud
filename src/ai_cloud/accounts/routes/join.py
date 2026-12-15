# SPDX-License-Identifier: MIT
"""``/join``, the page that an invitation's link opens in a browser: how to open it in the app, or
how to get the app (the app API, Invitations; ai-platform's ADR-0009, decision 3).

The invitation's code is the link's fragment, which a browser sends to nobody. So the page says
nothing of the home or of whether the invitation still holds, which the app asks the cloud; and its
own script, the only one that may run there, hands the code to the app and to nothing else.
"""

from base64 import b64encode
from hashlib import sha256

from fastapi import APIRouter
from fastapi.requests import Request
from fastapi.responses import HTMLResponse, Response
from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup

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


def join_routes(settings: JoinSettings, catalogs: Catalogs) -> APIRouter:
    """The page, in the language that each request prefers."""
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
            app_link=settings.app_link,
            stores={store: address for store, address in stores.items() if address},
            script=script,
            style=style,
        )
        return HTMLResponse(body, headers=headers)

    routes = APIRouter()
    # Starlette's own route, which answers HEAD as well as GET (RFC 9110, 9.1), as FastAPI's do not.
    routes.add_route("/join", join)
    return routes

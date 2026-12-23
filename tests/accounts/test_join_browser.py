# SPDX-License-Identifier: MIT
"""``/join`` in a browser, the machine's own Chrome: what a person sees of an invitation's link, and
that its code reaches nothing but the app (the app API, Invitations). The api is served by uvicorn,
as the api process serves it."""

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI
from playwright.async_api import Browser, Page, async_playwright, expect
from rooms import KEYS as LIVEKIT_KEYS

from ai_cloud.entry.api import ApiSecrets, ApiServer, create_app, server_config
from ai_cloud.shared.catalog import read_catalogs
from ai_cloud.shared.jose import SigningKeys

pytestmark = pytest.mark.anyio

CODE = "q0Zx-" * 8 + "_9A"
ANOTHER = "Zk3_w" * 8 + "B-1"
APP = "\u2068Example\u2069"  # its name, isolated from the text around it
INVITED = {
    "en-US": ("You have an invitation", f"Open {APP}"),
    "vi-VN": ("Bạn có một lời mời", f"Mở {APP}"),
}
NOT_INVITED = {
    "en-US": "This link has no invitation",
    "vi-VN": "Đường liên kết này không có lời mời",
}


class Received:
    """The application, and all that its requests said."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self.paths: list[str] = []
        self.said = b""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        async def heard() -> Any:
            message = await receive()
            self.said += message.get("body", b"")
            return message

        self.paths.append(scope["path"])
        self.said += scope["raw_path"] + scope["query_string"]
        self.said += b"".join(name + value for name, value in scope["headers"])
        await self._app(scope, heard, send)


class Site:
    """The api and a browser that opens its pages."""

    def __init__(
        self, browser: Browser, address: str, received: Received, devices: dict[str, Any]
    ) -> None:
        self.address = address
        # A phone, as Playwright describes it, but in the browser that the others use.
        self.phone = {
            name: value
            for name, value in devices["Pixel 7"].items()
            if name != "default_browser_type"
        }
        self.received = received
        self.asked: list[str] = []  # every address that the pages asked for
        self.complaints: list[str] = []  # their errors, and what their policy refused
        self._browser = browser

    async def page(self, locale: str = "en-US", **context: Any) -> Page:
        page = await (await self._browser.new_context(locale=locale, **context)).new_page()
        page.on("request", lambda request: self.asked.append(request.url))
        page.on("console", lambda message: self.complaints.append(message.text))
        page.on("pageerror", lambda error: self.complaints.append(str(error)))
        return page


@pytest.fixture
async def site(make_settings: Any, jwk_set: Callable[[int], str]) -> AsyncIterator[Site]:
    app = {"app_name": "Example", "app_id": "com.example.app"}
    settings = make_settings(accounts={"join": app})
    # The page reaches neither PostgreSQL nor Redis.
    secrets = ApiSecrets(
        "postgresql://cloud@127.0.0.1:1/cloud",
        "redis://127.0.0.1:1/0",
        SigningKeys.from_jwk_set(jwk_set(1)),
        LIVEKIT_KEYS,
    )
    app = create_app(settings, secrets, read_catalogs())
    received = Received(app)
    async with _served(app, received, settings) as address, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        try:
            yield Site(browser, address, received, playwright.devices)
        finally:
            await browser.close()


@asynccontextmanager
async def _served(app: FastAPI, received: Received, settings: Any) -> AsyncIterator[str]:
    config = server_config(received, settings, host="127.0.0.1", port=0, lifespan="off")
    server = ApiServer(config, app.state.going_away)
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(5):
        while not server.started:
            assert not serving.done(), "the server stopped"
            await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/join"
    finally:
        server.should_exit = True
        await serving


async def sees(page: Page, title: str) -> None:
    """One heading is in sight, and the tab has its words."""
    await expect(page.locator("h1:visible")).to_have_text([title])
    await expect(page).to_have_title(title)


def contrast(*colours: str) -> float:
    """The contrast ratio of two CSS colours, ``rgb(…)``, by WCAG 2.2's glossary."""

    def luminance(colour: str) -> float:
        linear = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in (int(each) / 255 for each in re.findall(r"\d+", colour)[:3])
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    lighter, darker = sorted(map(luminance, colours), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize("locale", INVITED)
async def test_an_invitation_opens_in_the_app(site: Site, locale: str) -> None:
    page = await site.page(locale, **site.phone)
    opened: list[str] = []  # what the page itself goes to
    devtools = await page.context.new_cdp_session(page)
    devtools.on("Page.frameRequestedNavigation", lambda event: opened.append(event["url"]))
    await devtools.send("Page.enable")
    await page.goto(f"{site.address}#{CODE}")
    title, button = INVITED[locale]
    await sees(page, title)
    # As wide as the phone's screen, not as a computer's (the page's viewport).
    assert await page.evaluate("innerWidth") == site.phone["viewport"]["width"]
    link = page.get_by_role("link", name=button)
    await expect(link).to_be_visible()
    await expect(link).to_have_attribute("href", f"com.example.app://join#{CODE}")
    assert opened == []  # not until the person asks
    await link.click()
    async with asyncio.timeout(5):
        while not opened:
            await asyncio.sleep(0.01)
    assert opened == [f"com.example.app://join#{CODE}"]


@pytest.mark.parametrize("locale", NOT_INVITED)
async def test_a_link_without_its_whole_code_says_so(site: Site, locale: str) -> None:
    cut = CODE[:-1]
    for fragment in [
        "",
        "#",
        f"#{cut}",
        f"#{CODE}A",
        f"#{cut}.",
        f"#x{cut}~",
        f"#{CODE}%0A",
        "#<b>",
    ]:
        page = await site.page(locale)
        await page.goto(site.address + fragment)
        await sees(page, NOT_INVITED[locale])
        await expect(page.locator("a:visible")).to_have_count(0)


async def test_the_keyboard_s_place_can_be_seen(site: Site) -> None:
    """The button's focus ring stands out from the page around it by at least the 3:1 that WCAG
    2.2 asks of a component's state (1.4.11), in either theme."""
    around: set[str] = set()
    for scheme in ["light", "dark"]:
        page = await site.page(color_scheme=scheme)
        await page.goto(f"{site.address}#{CODE}")
        link = page.get_by_role("link", name=f"Open {APP}")
        await page.keyboard.press("Tab")
        await expect(link).to_be_focused()
        style, ring = await link.evaluate(
            "link => [getComputedStyle(link).outlineStyle, getComputedStyle(link).outlineColor]"
        )
        # The page's own background, which none of its elements covers.
        page_colour = await page.evaluate(
            """() => {
                const probe = document.body.appendChild(document.createElement("div"));
                probe.style.backgroundColor = "Canvas";
                const colour = getComputedStyle(probe).backgroundColor;
                probe.remove();
                return colour;
            }"""
        )
        assert style == "solid"
        assert contrast(ring, page_colour) >= 3, (scheme, ring, page_colour)
        around.add(page_colour)
    assert len(around) == 2  # the two themes are two


async def test_another_link_in_the_same_tab_is_another_invitation(site: Site) -> None:
    page = await site.page()
    await page.goto(f"{site.address}#{CODE}")
    await page.goto(f"{site.address}#{ANOTHER}")
    link = page.get_by_role("link", name=f"Open {APP}")
    await expect(link).to_have_attribute("href", f"com.example.app://join#{ANOTHER}")
    await page.goto(f"{site.address}#{ANOTHER[:-1]}")
    await sees(page, NOT_INVITED["en-US"])
    await page.goto(f"{site.address}#{CODE}")
    await sees(page, INVITED["en-US"][0])
    await expect(link).to_have_attribute("href", f"com.example.app://join#{CODE}")
    assert site.received.paths == ["/join"]


async def test_the_code_stays_in_the_browser(site: Site) -> None:
    page = await site.page()
    await page.goto(f"{site.address}#{CODE}")
    await sees(page, INVITED["en-US"][0])
    # The policy lets the page's own script and style in, or Chrome says so on the console. Later
    # it says there that no app of this machine takes the link.
    assert site.complaints == []
    await page.get_by_role("link", name=f"Open {APP}").click()
    await page.reload()
    await sees(page, INVITED["en-US"][0])
    assert b"/join" in site.received.said
    assert CODE.encode() not in site.received.said
    # The page, the app's link, and the page again: Playwright names them without the fragment.
    assert site.asked == [site.address, "com.example.app://join", site.address]
    kept = "document.cookie.length + localStorage.length + sessionStorage.length"
    assert await page.evaluate(kept) == 0


async def test_without_its_script_the_page_still_says_what_to_do(site: Site) -> None:
    page = await site.page("vi-VN", java_script_enabled=False)
    await page.goto(f"{site.address}#{CODE}")
    await sees(page, INVITED["vi-VN"][0])
    await expect(page.locator("main:visible")).to_contain_text(f"Hãy mở lời mời trong {APP}")
    await expect(page.locator("a:visible")).to_have_count(0)

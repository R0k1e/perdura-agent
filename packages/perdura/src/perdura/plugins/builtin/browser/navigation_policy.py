"""Session-owned refusal of documents outside the browser's HTTP vocabulary."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from perdura.abi.tool.results import KernelError
from perdura.plugins.builtin.browser.operation_budget import CLOSE_BOUND_MS

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Frame, Page, Route, WebSocketRoute


_NON_HTTP_REQUEST = re.compile(r"^(?!(?:https?|data|blob):)[a-z][a-z0-9+.-]*:", re.I)
_WEBSOCKET_REQUEST = re.compile(r"^wss?:", re.I)


class BrowserNavigationDenied(KernelError):
    """A document or request named an unsupported browser scheme."""


def require_http_navigation(url: str) -> None:
    if urlsplit(url).scheme.lower() not in {"http", "https"}:
        raise BrowserNavigationDenied(
            "Browser navigation requires an HTTP(S) URL; "
            "data/blob content is limited to the current page's subresources"
        )


class BrowserNavigationPolicy:
    """Own event-triggered page termination until the browser resource closes."""

    def __init__(self) -> None:
        self._refusals: dict[Page, BrowserNavigationDenied] = {}
        self._closing: dict[Page, asyncio.Task[None]] = {}
        self._frames: set[Frame] = set()
        self._openers: dict[Page, Page] = {}

    async def install(self, context: BrowserContext) -> None:
        await context.route(_NON_HTTP_REQUEST, self._route)
        await context.route_web_socket(_WEBSOCKET_REQUEST, self._websocket)
        context.on("page", self._watch_page)

    async def _websocket(self, route: WebSocketRoute) -> None:
        await route.close(code=1008, reason="Browser external requests require HTTP(S)")

    def _watch_page(self, page: Page) -> None:
        page.on("framenavigated", self._document)
        page.on("framedetached", self._forget_frame)
        page.on("popup", lambda popup: self._watch_popup(page, popup))
        if page.url != "about:blank":
            self._document(page.main_frame)
        else:
            self._frames.add(page.main_frame)

    def _watch_popup(self, opener: Page, popup: Page) -> None:
        self._openers[popup] = opener
        if popup in self._refusals:
            self._refuse(opener)

    def _forget_frame(self, frame: Frame) -> None:
        self._frames.discard(frame)

    def _refuse(self, page: Page) -> None:
        self._refusals[page] = BrowserNavigationDenied(
            "Browser refused a non-HTTP(S) document or request; "
            "data/blob content is limited to same-page subresources"
        )
        opener = self._openers.get(page)
        if opener is not None:
            self._refusals[opener] = self._refusals[page]
            self._schedule_close(opener)

    def _document(self, frame: Frame) -> None:
        scheme = urlsplit(frame.url).scheme.lower()
        initial_blank = frame.url == "about:blank" and frame not in self._frames
        self._frames.add(frame)
        if scheme in {"http", "https"} or frame.url == "chrome-error://chromewebdata/":
            return
        if frame.url == "about:srcdoc":
            main_frame = frame.page.main_frame
            if frame is not main_frame and main_frame.url.startswith(
                ("http://", "https://")
            ):
                return
        if initial_blank:
            return
        self._refuse(frame.page)
        self._schedule_close(frame.page)

    def _schedule_close(self, page: Page) -> None:
        if page not in self._closing and not page.is_closed():
            self._closing[page] = asyncio.create_task(self._close_page(page))

    async def _close_page(self, page: Page) -> None:
        opener = await page.opener()
        if opener is not None:
            self._refuse(opener)
            self._schedule_close(opener)
        if not page.is_closed():
            await asyncio.wait_for(page.close(), timeout=CLOSE_BOUND_MS / 1000)

    async def _route(self, route: Route) -> None:
        request = route.request
        page = request.frame.page
        self._refuse(page)
        opener = await page.opener()
        if opener is not None:
            self._refuse(opener)
        await route.abort("blockedbyclient")

    async def check(self, page: Page) -> None:
        closing = self._closing.pop(page, None)
        if closing is not None:
            await closing
        refusal = self._refusals.pop(page, None)
        if refusal is not None:
            raise refusal

    async def close(self) -> None:
        pending = tuple(self._closing.values())
        for closing in pending:
            closing.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._closing.clear()
        self._frames.clear()
        self._openers.clear()
        self._refusals.clear()

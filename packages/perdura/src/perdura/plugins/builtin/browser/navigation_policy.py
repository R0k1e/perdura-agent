"""Session-owned refusal of documents outside the browser's HTTP vocabulary."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import anyio
from perdura.abi.tool.results import KernelError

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


def _refusal() -> BrowserNavigationDenied:
    return BrowserNavigationDenied(
        "Browser refused a non-HTTP(S) document or request; "
        "data/blob content is limited to same-page subresources"
    )


class BrowserNavigationPolicy:
    """Own the refusal of a page's documents and requests for one browser session.

    A refused request is told once and leaves its page in use. A refused document
    withdraws its page: every call on it is refused from then on, whatever
    happens to the close the policy starts. `end_page` owns that close and must
    return only when the page is gone.
    """

    def __init__(self, end_page: Callable[[Page], Awaitable[None]]) -> None:
        self._end_page = end_page
        self._refusals: set[Page] = set()
        # The withdrawn pages. An entry stays: its page never serves again.
        self._closing: dict[Page, asyncio.Task[None]] = {}
        self._serving: dict[Page, set[anyio.CancelScope]] = {}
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
        self._refusals.add(page)
        opener = self._openers.get(page)
        if opener is not None:
            self._refusals.add(opener)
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
            for scope in self._serving.get(page, ()):
                scope.cancel()

    async def _close_page(self, page: Page) -> None:
        opener = await page.opener()
        if opener is not None:
            self._refuse(opener)
            self._schedule_close(opener)
        await self._end_page(page)

    async def _route(self, route: Route) -> None:
        request = route.request
        page = request.frame.page
        self._refuse(page)
        opener = await page.opener()
        if opener is not None:
            self._refuse(opener)
        await route.abort("blockedbyclient")

    def withdrawn(self, page: Page) -> bool:
        """Whether the page showed a refused document and is being closed."""

        return page in self._closing

    def require_served(self, page: Page) -> None:
        if self.withdrawn(page):
            raise _refusal()

    def check(self, page: Page) -> None:
        """Raise the refusal the page holds; one of a request only is then told."""

        self.require_served(page)
        if page in self._refusals:
            self._refusals.remove(page)
            raise _refusal()

    @contextmanager
    def serving(self, page: Page) -> Iterator[None]:
        """Serve one call on the page, and end it when the page is withdrawn."""

        self.require_served(page)
        scopes = self._serving.setdefault(page, set())
        with anyio.CancelScope() as scope:
            scopes.add(scope)
            try:
                yield
            except Exception:
                self.require_served(page)
                raise
            finally:
                scopes.discard(scope)
                if not scopes:
                    self._serving.pop(page, None)
        self.require_served(page)

    async def close(self) -> None:
        # A close that did not end closes the session from its own task.
        current = asyncio.current_task()
        pending = tuple(
            closing for closing in self._closing.values() if closing is not current
        )
        for closing in pending:
            closing.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._frames.clear()
        self._openers.clear()

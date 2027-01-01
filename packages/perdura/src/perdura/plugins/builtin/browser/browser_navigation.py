"""A navigation settles its failure, and absorbs one transient proxy-side reset.

Chromium answers a failed navigation before it has committed and loaded the
chrome-error://chromewebdata/ document it shows for that failure. A close sent
to a page in that window, when the page was already showing an error document,
is acknowledged and then dropped, and a navigation made in it is interrupted.
So an attempt that fails onto an error document returns only once that
document has loaded.

Chromium's stable, publicly documented net-error vocabulary
(net/base/net_error_list.h) for a request that never reached a peer able to
answer it: the local proxy's client-facing socket (Playwright to the Browser's own
`BrowserNetworkProxy`) was reset or closed before any response arrived. Both are
the same benign-noise family `BrowserNetworkProxy._accept` already treats as a
hangup, not a proxy fault, so a navigation retries once instead of pushing it up
to the Agent as a failure. A mid-body failure (a committed navigation whose load
never completes) surfaces as a Playwright TimeoutError, not one of these
messages, and is intentionally not retried here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from loguru import logger
from perdura.plugins.builtin.browser.playwright_api import (
    PlaywrightError,
    PlaywrightTimeoutError,
)

if TYPE_CHECKING:
    from playwright.async_api import Page

_TRANSIENT_NAVIGATE_ERROR_MARKERS = (
    "net::ERR_CONNECTION_RESET",
    "net::ERR_CONNECTION_ABORTED",
    "net::ERR_EMPTY_RESPONSE",
    "net::ERR_CONNECTION_CLOSED",
    "net::ERR_SOCKET_NOT_CONNECTED",
)

_NET_ERROR_MARKER = "net::ERR_"
# The one net error Chromium reports without committing an error document.
_NO_ERROR_DOCUMENT_MARKER = "net::ERR_ABORTED"


def _message(error: PlaywrightError) -> str:
    return error.message or str(error)


def is_transient_navigate_error(error: Exception) -> bool:
    if not isinstance(error, PlaywrightError):
        return False
    message = _message(error)
    return any(marker in message for marker in _TRANSIENT_NAVIGATE_ERROR_MARKERS)


def _commits_error_document(error: Exception) -> bool:
    if not isinstance(error, PlaywrightError) or isinstance(
        error, PlaywrightTimeoutError
    ):
        return False
    message = _message(error)
    return _NET_ERROR_MARKER in message and _NO_ERROR_DOCUMENT_MARKER not in message


async def _settled_attempt(
    page: Page,
    navigate: Callable[[], Awaitable[object]],
    settle_seconds: Callable[[], float],
) -> object:
    """Make one attempt; a failure returns once its error document has loaded.

    The listener is attached before the attempt, so a load that lands before the
    failure reaches Python is not missed. The wait is bounded by what the call
    has left; when that runs out the failure is raised unchanged all the same.
    """
    loaded: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def on_load(_page: Page) -> None:
        if not loaded.done():
            loaded.set_result(None)

    page.on("load", on_load)
    try:
        try:
            return await navigate()
        except Exception as error:
            if _commits_error_document(error):
                await asyncio.wait({loaded}, timeout=max(settle_seconds(), 0.0))
            raise
    finally:
        page.remove_listener("load", on_load)
        loaded.cancel()


async def navigate_once_more_on_reset(
    page: Page,
    navigate: Callable[[], Awaitable[object]],
    *,
    call: str,
    settle_seconds: Callable[[], float],
) -> object:
    """Make the navigation, and make it once more if a proxy reset ended it."""
    try:
        return await _settled_attempt(page, navigate, settle_seconds)
    except Exception as error:
        if not is_transient_navigate_error(error):
            raise
        logger.debug(
            "Browser navigate retrying once after a transient proxy disconnect "
            "location=browser_navigation.py:navigate_once_more_on_reset "
            "op={call!r} reason={reason!r}",
            call=call,
            reason=error,
        )
        return await _settled_attempt(page, navigate, settle_seconds)

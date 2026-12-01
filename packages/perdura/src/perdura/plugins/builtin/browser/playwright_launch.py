"""Starting Playwright for a browser session: the browser plugin's launch entry.

`BrowserDriver` names this module by reference and the Host resolves it when
the first session opens, so registering the plugin does not load Playwright.
"""

from __future__ import annotations

from playwright.async_api import Playwright, async_playwright


async def start_playwright() -> Playwright:
    return await async_playwright().start()


__all__ = ["start_playwright"]

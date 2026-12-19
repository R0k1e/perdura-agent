"""The Playwright names the browser Plugin's registration closure reaches.

Playwright is installed on demand (`perdura plugin-deps install tool-browser`),
so registering the Plugin must import without it. The exception classes below
are Playwright's own when it is installed; without it nothing can raise them
and the stand-ins are never matched. Anything else of Playwright's is read
through `async_api()` at the call that needs it.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
else:
    try:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    except ModuleNotFoundError:

        class PlaywrightError(Exception):
            """Stand-in while Playwright is not installed."""

        class PlaywrightTimeoutError(PlaywrightError):
            """Stand-in while Playwright is not installed."""


def async_api() -> ModuleType:
    """Playwright's async API, imported on the first call that needs it."""

    return importlib.import_module("playwright.async_api")


__all__ = ["PlaywrightError", "PlaywrightTimeoutError", "async_api"]

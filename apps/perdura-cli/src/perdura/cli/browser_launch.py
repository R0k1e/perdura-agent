"""The Dashboard's sign-in link and browser tab, once the Host is ready.

Opening the browser is a convenience, never part of the server contract: it must
not block, fail or delay the server, so it runs in a daemon thread.

Targeting 127.0.0.1 keeps the opened URL reachable by the local browser
regardless of which interface the server also advertises.
"""

from __future__ import annotations

import threading
import webbrowser
from collections.abc import Callable

from loguru import logger

_LOOPBACK_HOST = "127.0.0.1"
_DASHBOARD_PATH = "/dashboard/ui"


def dashboard_url(port: int) -> str:
    """Loopback dashboard URL the local browser should open."""
    return f"http://{_LOOPBACK_HOST}:{port}{_DASHBOARD_PATH}"


def _launch(
    port: int,
    sign_in_url: Callable[[], str],
    open_browser: bool,
    opener: Callable[[str], bool],
) -> None:
    try:
        url = sign_in_url()
        if not open_browser:
            return
        opened = opener(url)
    except Exception as error:
        logger.warning(
            "Dashboard is ready at {url}, but sign-in launch failed ({kind}). Run perdura dashboard.",
            url=dashboard_url(port),
            kind=type(error).__name__,
        )
        return
    if not opened:
        logger.warning(
            "Dashboard is ready at {url}, but no browser was opened",
            url=dashboard_url(port),
        )


def launch_dashboard(
    port: int,
    *,
    sign_in_url: Callable[[], str],
    open_browser: bool = True,
    opener: Callable[[str], bool] = webbrowser.open,
) -> threading.Thread:
    """Print the link of a ready Host and open it, beside the server.

    The thread is returned so that a caller can join it; the server never waits.
    """
    thread = threading.Thread(
        target=_launch,
        args=(port, sign_in_url, open_browser, opener),
        name="perdura-dashboard-browser-open",
        daemon=True,
    )
    thread.start()
    return thread

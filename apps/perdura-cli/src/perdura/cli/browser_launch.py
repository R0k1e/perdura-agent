"""Best-effort dashboard browser launch for interactive `perdura start`.

Opening the browser is a first-run convenience, never part of the server
contract: it must not block, fail, or delay the server. So a *bounded* readiness
probe runs in a daemon thread and opens the browser only once the local HTTP app
answers a readiness route. A listening socket is not enough: uvicorn can bind
before routers/dependencies are ready, which still gives the user a transient
broken dashboard.

Targeting 127.0.0.1 keeps the opened URL reachable by the local browser
regardless of which interface the server also advertises.
"""

from __future__ import annotations

import threading
import time
import webbrowser
from collections.abc import Callable
from http.client import HTTPConnection

from loguru import logger

_LOOPBACK_HOST = "127.0.0.1"
_DASHBOARD_PATH = "/dashboard/ui"
_READINESS_PATH = _DASHBOARD_PATH
_PROBE_TIMEOUT_SECONDS = 60.0
_PROBE_INTERVAL_SECONDS = 0.5
_HTTP_TIMEOUT_SECONDS = 2.0


def dashboard_url(port: int) -> str:
    """Loopback dashboard URL the local browser should open."""
    return f"http://{_LOOPBACK_HOST}:{port}{_DASHBOARD_PATH}"


def _http_app_ready(port: int) -> bool:
    connection = HTTPConnection(_LOOPBACK_HOST, port, timeout=_HTTP_TIMEOUT_SECONDS)
    try:
        connection.request("GET", _READINESS_PATH)
        response = connection.getresponse()
        return response.status == 200
    except OSError:
        return False
    finally:
        connection.close()


def _open_when_ready(
    port: int,
    sign_in_url: Callable[[], str],
    open_browser: bool,
    opener: Callable[[str], bool],
    timeout_seconds: float,
    interval_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if _http_app_ready(port):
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
            return
        time.sleep(interval_seconds)
    # The app never became ready within the budget; the server's own log carries
    # the cause. Opening nothing is correct — a broken dashboard tab is worse
    # than no tab.


def launch_dashboard_when_ready(
    port: int,
    *,
    sign_in_url: Callable[[], str],
    open_browser: bool = True,
    opener: Callable[[str], bool] = webbrowser.open,
    timeout_seconds: float = _PROBE_TIMEOUT_SECONDS,
    interval_seconds: float = _PROBE_INTERVAL_SECONDS,
) -> threading.Thread:
    """Start a daemon thread that opens the dashboard once the app is ready.

    Returns the thread so callers (and tests) can join it; the server itself
    never waits on it.
    """
    thread = threading.Thread(
        target=_open_when_ready,
        args=(
            port,
            sign_in_url,
            open_browser,
            opener,
            timeout_seconds,
            interval_seconds,
        ),
        name="perdura-dashboard-browser-open",
        daemon=True,
    )
    thread.start()
    return thread

"""Plain summaries of the live Playwright objects a page hands back.

`Page.console_messages()`, `page_errors()` and `requests()` return live
Playwright objects, which cannot leave the Host. The Agent gets plain dicts of what
it can read from them, without headers and without bodies, which can carry
credentials. A navigation returns Playwright's live `Response`, or None; the
Agent gets the facts the Response states about itself under Playwright's own
names, or None. This is the one place those results stop being Playwright's.
"""

from __future__ import annotations

from collections.abc import Callable


def _console_message(message: object) -> dict[str, object]:
    location = getattr(message, "location", None)
    url = location.get("url") if isinstance(location, dict) else None
    return {
        "type": str(getattr(message, "type", "")),
        "text": str(getattr(message, "text", "")),
        "url": str(url or ""),
        "timestamp": float(getattr(message, "timestamp", 0.0) or 0.0),
    }


def _page_error(error: object) -> dict[str, object]:
    return {
        "name": str(getattr(error, "name", "")),
        "message": str(getattr(error, "message", "")),
    }


def _request(request: object) -> dict[str, object]:
    response = getattr(request, "existing_response", None)
    status = getattr(response, "status", None)
    return {
        "method": str(getattr(request, "method", "")),
        "url": str(getattr(request, "url", "")),
        "resource_type": str(getattr(request, "resource_type", "")),
        "status": status if isinstance(status, int) else None,
    }


NAVIGATION_RESPONSE_FIELDS = ("url", "status", "status_text", "ok")
"""The attributes of Playwright's Response a navigation hands the Agent, by name."""

NAVIGATION_RESPONSE_RETURNS = "dict[str, str | int | bool] | None"
"""What the Agent's declaration says a navigation returns."""


def navigation_response(response: object) -> dict[str, object] | None:
    """What Playwright's navigation returned: its Response's own facts, or None."""
    if response is None:
        return None
    return {name: getattr(response, name) for name in NAVIGATION_RESPONSE_FIELDS}


_SUMMARIES: dict[str, Callable[[object], dict[str, object]]] = {
    "console_messages": _console_message,
    "page_errors": _page_error,
    "requests": _request,
}

SUMMARIZED_MEMBERS = frozenset(_SUMMARIES)


def summarize(member_name: str, items: object) -> list[dict[str, object]]:
    """The plain dicts for the live objects `member_name` returned."""
    if not isinstance(items, list):
        raise TypeError(
            f"{member_name}: Playwright returned {type(items).__name__}, not a list"
        )
    return [_SUMMARIES[member_name](item) for item in items]

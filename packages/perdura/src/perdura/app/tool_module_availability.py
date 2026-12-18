"""Which built-in tool modules this Host declares, and which it names as absent.

A module is withdrawn because the Host cannot run what it drives: a browser
whose Chromium executable is absent is declared to no Agent, so none is taught
a callable that would fail inside a Step.
"""

from __future__ import annotations

from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.permission import PERMISSIONS_TOOL_MODULE
from perdura.abi.tool.documentation_snapshot import AbsentModule, AbsentModuleReason

BROWSER_INSTALLATION = "perdura plugin-deps install tool-browser"
"""The command a person runs to install the browser the Host cannot launch."""


def absent_tool_modules(*, chromium_ready: bool) -> dict[str, AbsentModule]:
    """The withdrawn modules the Agent is told are absent, with their reason.

    Withdrawal alone leaves the Agent unable to learn that a task needs the
    browser; this names the fact and leaves every callable withdrawn.
    """

    if chromium_ready:
        return {}
    return {
        BROWSER_TOOL_MODULE: AbsentModule(
            reason=AbsentModuleReason.NOT_INSTALLED,
            installation=BROWSER_INSTALLATION,
        )
    }


def withdrawn_tool_modules(*, chromium_ready: bool) -> frozenset[str]:
    """The built-in tool modules this Host does not declare."""

    withdrawn: set[str] = set()
    if not chromium_ready:
        withdrawn.add(BROWSER_TOOL_MODULE)
    # Permission teaching is withdrawn. request_approval stays callable.
    withdrawn.add(PERMISSIONS_TOOL_MODULE)
    return frozenset(withdrawn)


__all__ = [
    "BROWSER_INSTALLATION",
    "absent_tool_modules",
    "withdrawn_tool_modules",
]

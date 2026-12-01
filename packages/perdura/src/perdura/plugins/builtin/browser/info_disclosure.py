"""Which browser Handle methods carry signatures on the Handle info page."""

from __future__ import annotations

from perdura.plugins.builtin.browser.locator_members import LocatorMember
from perdura.plugins.builtin.browser.locator_surface_generated import (
    LOCATOR_MEMBERS,
    PAGE_MEMBERS,
    SESSION_MEMBERS,
)


def _entry_names(members: tuple[LocatorMember, ...]) -> frozenset[str]:
    return frozenset(
        member.name for member in members if member.exposed and member.info_entry
    )


HANDLE_INFO_ENTRY_METHODS: dict[str, frozenset[str]] = {
    "LocatorHandle": _entry_names(LOCATOR_MEMBERS),
    "PageHandle": _entry_names(PAGE_MEMBERS),
    "BrowserSession": _entry_names(SESSION_MEMBERS),
}


__all__ = ["HANDLE_INFO_ENTRY_METHODS"]

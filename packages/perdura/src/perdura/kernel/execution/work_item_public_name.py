"""The one mint for an Agent-visible WorkItem public name."""

from __future__ import annotations

import re

WORK_ITEM_HANDLE_TYPE = "WorkItemHandle"
FALLBACK_PUBLIC_NAME = "work"

_NON_SLUG = re.compile(r"[^a-z0-9]+")
_REPEATED_UNDERSCORE = re.compile(r"_+")
_PUBLIC_NAME = re.compile(r"[a-z][a-z0-9_]*")


def slug_from_work_item_goal(goal: str) -> str | None:
    """Return the goal as a public name, or None when it is not one."""

    slug = _REPEATED_UNDERSCORE.sub("_", _NON_SLUG.sub("_", goal.strip().lower()))
    slug = slug.strip("_")
    if _PUBLIC_NAME.fullmatch(slug) is None:
        return None
    return slug


def mint_work_item_public_name(goal: str, taken: set[str]) -> str:
    """Choose one unused public name for an open WorkItem.

    Prefers the goal slug when it matches ``[a-z][a-z0-9_]*`` and is free.
    Otherwise ``work``, then ``work_2``…. Names in ``taken`` (already bound,
    kernel, or ``_``-prefixed) are skipped.
    """

    slug = slug_from_work_item_goal(goal)
    if slug is not None and slug not in taken:
        return slug
    if FALLBACK_PUBLIC_NAME not in taken:
        return FALLBACK_PUBLIC_NAME
    index = 2
    while True:
        candidate = f"{FALLBACK_PUBLIC_NAME}_{index}"
        if candidate not in taken:
            return candidate
        index += 1

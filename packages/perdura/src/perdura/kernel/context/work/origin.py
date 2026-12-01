"""Origin of a WorkItem, fixed at creation and never revised."""

from __future__ import annotations

from enum import StrEnum


class WorkItemOrigin(StrEnum):
    """Which code path produced one WorkItem.

    The origin travels on the command from its producer. Runtime-owned
    maintenance items remain distinct from Agent-created work; provisioning
    creates no default greeting item.
    """

    AGENT = "agent"
    MAINTENANCE = "maintenance"
    RUNTIME = "runtime"


__all__ = ["WorkItemOrigin"]

"""Who a Context is and what it declares now."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    RECLAIM_ARCHIVE,
    WORKSPACE_GRANTS,
    context_record,
)
from perdura.primitive.identities import LogPosition


@dataclass(frozen=True, slots=True)
class ContextNow:
    """Who a Context is and what it declares, at `position`.

    Every row behind it is one that a person or an Agent wrote for the Context
    itself, so it does not grow with what the Context did. It carries authority:
    ask again after a commit, and decide an effect on the rows of its Command.
    """

    position: LogPosition
    record: ContextRecord
    workspace_grants: tuple[AlwaysAllowEntry, ...] = ()
    # Whether a person archived what an automatic reclaim had closed.
    reclaim_archived: bool = False


def context_now(rows: ContextRows) -> ContextNow:
    grants = rows.get(WORKSPACE_GRANTS, "singleton")
    return ContextNow(
        position=rows.position,
        record=context_record(rows),
        workspace_grants=() if grants is None else grants.entries,
        reclaim_archived=rows.get(RECLAIM_ARCHIVE, "singleton") is not None,
    )


__all__ = ["ContextNow", "context_now"]

"""Who a Context is and what it declares now."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CONTEXT_DECLARATION_KINDS,
    RECLAIM_ARCHIVE,
    WORKSPACE_GRANTS,
    context_record_from_rows,
)
from perdura.kernel.messaging.rows import decode_stored
from perdura.primitive.identities import LogPosition

_CONTEXT_NOW_KINDS = (*CONTEXT_DECLARATION_KINDS, WORKSPACE_GRANTS, RECLAIM_ARCHIVE)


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
    metadata = rows.context
    by_kind = rows.stored_by_kind(*_CONTEXT_NOW_KINDS)
    grants_stored = next(
        (row for row in by_kind[WORKSPACE_GRANTS.name] if row.key == "singleton"),
        None,
    )
    grants = (
        None
        if grants_stored is None
        else decode_stored(WORKSPACE_GRANTS, grants_stored)
    )
    reclaim_stored = next(
        (row for row in by_kind[RECLAIM_ARCHIVE.name] if row.key == "singleton"),
        None,
    )
    reclaim_archived = (
        False
        if reclaim_stored is None
        else decode_stored(RECLAIM_ARCHIVE, reclaim_stored) is not None
    )
    return ContextNow(
        position=rows.position,
        record=context_record_from_rows(metadata, by_kind),
        workspace_grants=() if grants is None else grants.entries,
        reclaim_archived=reclaim_archived,
    )


__all__ = ["ContextNow", "context_now"]

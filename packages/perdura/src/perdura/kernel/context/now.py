"""Who a Context is and what it declares now."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.reads import ContextRows, StandingQuestion
from perdura.kernel.context.rows import (
    CONTEXT_DECLARATION_KINDS,
    RECLAIM_ARCHIVE,
    WORKSPACE_GRANTS,
    context_record_from_rows,
    singleton,
)
from perdura.primitive.identities import LogPosition

CONTEXT_NOW_KINDS = (*CONTEXT_DECLARATION_KINDS, WORKSPACE_GRANTS, RECLAIM_ARCHIVE)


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


@StandingQuestion
def _declared(
    rows: ContextRows,
) -> tuple[ContextRecord, tuple[AlwaysAllowEntry, ...], bool]:
    """All of it but the position, so that it outlives most commits."""

    metadata = rows.context
    by_kind = rows.stored_by_kind(*CONTEXT_NOW_KINDS)
    grants = singleton(WORKSPACE_GRANTS, by_kind[WORKSPACE_GRANTS.name])
    archive = singleton(RECLAIM_ARCHIVE, by_kind[RECLAIM_ARCHIVE.name])
    return (
        context_record_from_rows(metadata, by_kind),
        () if grants is None else grants.entries,
        archive is not None,
    )


@StandingQuestion
def context_now(rows: ContextRows) -> ContextNow:
    record, workspace_grants, reclaim_archived = _declared(rows)
    return ContextNow(
        position=rows.position,
        record=record,
        workspace_grants=workspace_grants,
        reclaim_archived=reclaim_archived,
    )


__all__ = ["CONTEXT_NOW_KINDS", "ContextNow", "context_now"]

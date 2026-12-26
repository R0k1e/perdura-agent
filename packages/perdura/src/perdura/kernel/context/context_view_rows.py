"""The lists ``me.context`` holds, read from a Context's rows."""

from __future__ import annotations

from perdura.kernel.context.context_editing import ContextView, instructions_entry
from perdura.kernel.context.rows import context_of
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    WorkspaceReading,
    current_state_entries,
    overridden,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import OccurredAt, OperationId


def context_view(
    rows: RowReader,
    *,
    maintenance_inference: OperationId | None = None,
    now: OccurredAt | None = None,
    workspaces: tuple[WorkspaceReading, ...] = (),
    timezone_name: str | None = None,
) -> ContextView:
    """The four lists: the staged ones inside the Maintenance that edits them."""

    sections = read_sections(rows)
    maintenance = sections.head.maintenance
    staged = (
        maintenance
        if maintenance is not None
        and maintenance.matches(inference_id=maintenance_inference)
        else None
    )
    shown_lists = sections if staged is None else staged
    facts = current_state_entries(
        StateReading(rows, now=now, workspaces=workspaces, timezone_name=timezone_name)
    )
    state = overridden(facts, sections.head.state_overrides)
    digests = {entry.id: entry.digest() for entry in facts}
    return ContextView(
        version=sections.head.version,
        maintenance=staged is not None,
        standing=(instructions_entry(context_of(rows)), *shown_lists.standing),
        history=shown_lists.history,
        tail=shown_lists.tail,
        state=state,
        state_facts={entry.id: digests[entry.id] for entry in state},
    )


__all__ = ["context_view"]

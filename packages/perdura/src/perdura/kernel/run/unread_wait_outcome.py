"""Which WorkItems hold a settled wait their Task has not yet been given."""

from __future__ import annotations

from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    CONTEXT_CHANGED_SCHEMA_VERSION,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.run.inbox_projection import (
    DeliverableInboxState,
    deliverable_pending,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import WorkItemId


def work_items_with_an_unread_wait_outcome(
    state: DeliverableInboxState,
    run: RunRecord,
) -> frozenset[WorkItemId]:
    """The WorkItems whose resolved wait this Task has not yet been given.

    An Operation wait settles in the batch that ends its last Operation, which
    may fall inside a Step that still means to park on it. Until the Task
    receives the wait-outcome line, the wait is satisfied but unconsumed, and
    it still counts as the WorkItem's wait for suspension.
    """

    unread: set[WorkItemId] = set()
    for delivery in deliverable_pending(state, run):
        frame = state.inbox.frame(delivery.message_id)
        if (
            frame.meta.name != CONTEXT_CHANGED
            or frame.schema_version != CONTEXT_CHANGED_SCHEMA_VERSION
        ):
            continue
        for line in ContextChanged.model_validate(frame.payload).lines:
            if (
                isinstance(line, WorkChangeLine)
                and line.transition is WorkChangeTransition.WAIT_RESOLVED
                and line.owner_context_id == run.invocation.context_id
                and line.work_item_id is not None
            ):
                unread.add(line.work_item_id)
    return frozenset(unread)


__all__ = ["work_items_with_an_unread_wait_outcome"]

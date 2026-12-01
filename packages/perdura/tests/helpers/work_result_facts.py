"""Construct immutable WorkItem result snapshots for read-boundary fixtures."""

from perdura.kernel.context.work.models import WorkCompleted
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkResultHead,
    WorkState,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


def recorded_result(
    work: WorkState,
    context_id: ContextId,
    payload: WorkCompleted,
    message_id: MessageId,
    at: OccurredAt,
) -> WorkState:
    result = payload.result
    if result is None:
        raise ValueError("A result fixture requires a completion with files")
    item = work.get(payload.work_item_id) or WorkItemRecord(
        work_item_id=payload.work_item_id, context_id=context_id, goal=result.goal
    )
    head = WorkResultHead(
        version=result.version,
        message_id=message_id,
        title=result.title,
        completed_at=at,
        file_count=len(result.resources),
        files=tuple(resource.name for resource in result.resources),
    )
    updated = item.model_copy(
        update={"phase": WorkPhase.COMPLETED, "results": (*item.results, head)}
    )
    return WorkState(
        items=(
            *(entry for entry in work.items if entry.work_item_id != item.work_item_id),
            updated,
        )
    )

"""Validate a WorkItem version against its immutable completion Message."""

from perdura.abi.notice.message import Message
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.primitive.identities import (
    WorkItemId,
)


def result_from_completion(
    message: Message, *, work_item_id: WorkItemId, head: WorkResultHead
) -> WorkResultVersion:
    payload = message.data
    if (
        message.meta.name != WORK_COMPLETED
        or not isinstance(payload, WorkCompleted)
        or payload.result is None
    ):
        raise ValueError("A result requires an immutable completion with files")
    result = payload.result
    if (
        message.meta.id,
        message.meta.at,
        payload.work_item_id,
        result.version,
        result.title,
        len(result.resources),
        tuple(resource.name for resource in result.resources),
    ) != (
        head.message_id,
        head.completed_at,
        work_item_id,
        head.version,
        head.title,
        head.file_count,
        head.files,
    ):
        raise ValueError("Completion disagrees with its recorded WorkItem version")
    return result

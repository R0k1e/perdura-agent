"""The Handle reads the latest version of its own WorkItem."""

from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkResultHead,
    WorkState,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, WorkItemId


def test_handle_result_is_latest_per_item() -> None:
    item = WorkItemRecord(
        work_item_id=WorkItemId("report"),
        context_id=ContextId("context"),
        goal="Report",
        results=(
            WorkResultHead(
                version=1,
                message_id=MessageId("first"),
                title="Draft",
                completed_at=OccurredAt(1),
                file_count=1,
                files=("draft.md",),
            ),
            WorkResultHead(
                version=2,
                message_id=MessageId("second"),
                title="Final",
                completed_at=OccurredAt(2),
                file_count=1,
                files=("report.md",),
            ),
        ),
    )
    other = WorkItemRecord(
        work_item_id=WorkItemId("other"), context_id=item.context_id, goal="Other"
    )
    state = WorkState(items=(item, other))
    result = project_work_item_handle_data(
        state, item.work_item_id, user_timezone=None, ref_locations={}
    )["result"]
    assert result == {"version": 2, "title": "Final", "files": ["report.md"], "at": 2.0}
    assert (
        project_work_item_handle_data(
            state, other.work_item_id, user_timezone=None, ref_locations={}
        )["result"]
        is None
    )

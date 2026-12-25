"""The Handle reads the latest version of its own WorkItem."""

from pathlib import Path

from helpers.context_store import open_context_store
from perdura.kernel.context.work.projection import work_item_handle_data
from perdura.kernel.context.work.records import WorkItemRecord, WorkResultHead
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, WorkItemId


async def test_handle_result_is_latest_per_item(tmp_path: Path) -> None:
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
    store = await open_context_store(tmp_path / "domain.db")
    await store.step(lambda tx: (tx.put(item), tx.put(other)))
    result, none = await store.read(
        lambda rows: tuple(
            work_item_handle_data(rows, held)["result"] for held in (item, other)
        )
    )
    await store.log.close()
    assert result == {"version": 2, "title": "Final", "files": ["report.md"], "at": 2.0}
    assert none is None

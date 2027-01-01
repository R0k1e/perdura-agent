"""WorkItem result versions remain contiguous across completion and reopen."""

from helpers.context_store import CONTEXT
from helpers.held_contexts import HeldContext
from helpers.work_rows import completes, delivered, resource
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import RESULT_VERSION, WORK_ITEM
from perdura.kernel.context.work.item_rows import (
    complete_work,
    create_work,
    start_work,
)
from perdura.kernel.context.work.models import CreateWorkItem, StartWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId

_ITEM = WorkItemId("report")


def _delivered(count: int) -> HeldContext:
    held = HeldContext(
        ContextRecord(
            context_id=CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    created = CreateWorkItem(
        work_item_id=_ITEM,
        context_id=CONTEXT,
        goal="Report",
        done_when=("The report exists.",),
        initial_refs=(),
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId("created"),
        occurred_at=OccurredAt(1),
    )
    held.write(lambda tx: create_work(tx, created))
    for index in range(1, count + 1):
        report = resource(f"resource-{index}", body=f"version {index}")
        held.write(lambda tx, report=report: tx.put(report))
        # A created item is active; each later version follows a reopen.
        if index > 1:
            reopened = StartWorkItem(
                work_item_id=_ITEM,
                message_id=MessageId(f"start-{index}"),
                occurred_at=OccurredAt(index * 2),
            )
            held.write(lambda tx, data=reopened: start_work(tx, data))
        completed = completes(
            str(_ITEM),
            f"complete-{index}",
            at=index * 2 + 1,
            files=(delivered("report.md", report),),
        )
        held.write(lambda tx, data=completed: complete_work(tx, data))
    return held


@given(count=st.integers(min_value=1, max_value=12))
def test_result_versions_replay_contiguously(count: int) -> None:
    held, again = _delivered(count), _delivered(count)

    versions = held.ask(lambda rows: rows.all(RESULT_VERSION))
    assert [row.version.ref.version for row in versions] == list(range(1, count + 1))
    assert len({row.version.ref.result_id for row in versions}) == 1
    assert again.ask(lambda rows: rows.all(RESULT_VERSION)) == versions
    assert again.ask(lambda rows: rows.all(WORK_ITEM)) == held.ask(
        lambda rows: rows.all(WORK_ITEM)
    )

"""WorkItem result versions remain contiguous across completion and reopen."""

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import Message
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.aggregate_reduction import reduce_context_work
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    decide_complete,
    decide_create,
    decide_start,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    WorkResultInput,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)


def _initial() -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=ContextId("context"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Results",
            instructions="Deliver",
        )
    )


def _apply(state: ContextState, messages: tuple[Message, ...]) -> ContextState:
    for message in messages:
        if str(message.meta.name).startswith("work."):
            state = ContextState.model_validate(reduce_context_work(state, message))
    return state


@given(count=st.integers(min_value=1, max_value=12))
def test_result_versions_replay_contiguously(count: int) -> None:
    state = _initial()
    item_id = WorkItemId("report")
    facts = list(
        decide_create(
            CreateWorkItem(
                work_item_id=item_id,
                context_id=state.record.context_id,
                goal="Report",
                done_when=("The report exists.",),
                initial_refs=(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId("created"),
                occurred_at=OccurredAt(1),
            ),
            state.work,
            ScheduleState(),
        )
    )
    state = _apply(state, tuple(facts))
    for index in range(1, count + 1):
        # A created item is active; each later version follows a reopen.
        started = (
            ()
            if index == 1
            else decide_start(
                StartWorkItem(
                    work_item_id=item_id,
                    message_id=MessageId(f"start-{index}"),
                    occurred_at=OccurredAt(index * 2),
                ),
                state.work,
                ScheduleState(),
            )
        )
        state = _apply(state, started)
        completed = decide_complete(
            CompleteWorkItem(
                work_item_id=item_id,
                message_id=MessageId(f"complete-{index}"),
                occurred_at=OccurredAt(index * 2 + 1),
                result=WorkResultInput(
                    title="Report",
                    resources=(
                        SubmittedResource(
                            resource_id=ResourceId(f"resource-{index}"),
                            name="report.md",
                        ),
                    ),
                ),
            ),
            state.work,
            ScheduleState(),
        )
        state = _apply(state, completed)
        facts.extend((*started, *completed))
    assert [head.version for head in state.work.require(item_id).results] == list(
        range(1, count + 1)
    )
    assert _apply(_initial(), tuple(facts)) == state

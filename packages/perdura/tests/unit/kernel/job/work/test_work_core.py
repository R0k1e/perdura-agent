from __future__ import annotations

import pytest
from helpers.work_item_grounding import grounding_refs
from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
)
from perdura.abi.resource_attachment import SubmittedResource
from perdura.kernel.context.work.cancel_decisions import decide_cancel_work_item
from perdura.kernel.context.work.decisions import (
    decide_complete_work_item,
    decide_create_work_item,
    decide_start_work_item,
    decide_update_work_item,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancellationReason,
    WorkItemId,
    WorkItemRecord,
    WorkPhase,
    WorkResultInput,
    WorkStarted,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WORK_CANCELLATION_NOTE_CHARS
from perdura.kernel.context.work.reducer import (
    reduce_work_cancelled,
    reduce_work_completed,
    reduce_work_created,
    reduce_work_started,
    reduce_work_updated,
)
from perdura.kernel.context.work.state import WorkRefusal, WorkTransitionError
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
)


def _create(
    state: WorkState,
    item_id: str,
    *,
    context_id: str = "context-1",
) -> WorkState:
    fact = decide_create_work_item(
        CreateWorkItem(
            work_item_id=WorkItemId(item_id),
            context_id=ContextId(context_id),
            goal=f"goal-{item_id}",
            initial_refs=grounding_refs(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId(f"created-{item_id}"),
            occurred_at=OccurredAt(1.0),
        ),
        state,
    )
    return reduce_work_created(state, fact)


def test_work_lifecycle_is_fsm_guarded() -> None:
    active = _create(WorkState(), "work-1")
    completed = reduce_work_completed(
        active,
        decide_complete_work_item(
            CompleteWorkItem(
                work_item_id=WorkItemId("work-1"),
                message_id=MessageId("completed-work-1"),
                occurred_at=OccurredAt(3.0),
            ),
            active,
        ),
    )

    assert completed.require(WorkItemId("work-1")).phase is WorkPhase.COMPLETED
    with pytest.raises(WorkTransitionError) as error_info:
        decide_cancel_work_item(
            CancelWorkItem(
                work_item_id=WorkItemId("work-1"),
                reason=WorkCancellationReason.REQUESTED,
                message_id=MessageId("cancelled-work-1"),
                occurred_at=OccurredAt(4.0),
            ),
            completed,
        )
    assert error_info.value.phase is WorkPhase.COMPLETED
    assert error_info.value.trigger == "cancel"
    assert error_info.value.allowed_triggers == ("start",)


def _cancel_command(
    *,
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED,
    note: str | None = None,
) -> CancelWorkItem:
    return CancelWorkItem(
        work_item_id=WorkItemId("work-1"),
        reason=WorkCancellationReason.REQUESTED,
        message_id=MessageId("cancelled-work-1"),
        occurred_at=OccurredAt(3.0),
        result=result,
        note=note,
    )


def test_a_cancel_carries_the_outcome_it_was_given() -> None:
    """CANCEL-OUTCOME-002/003/007: the kernel's own rule and fact."""

    state = _create(WorkState(), "work-1")

    # The default is today's cancel: no outcome stated, no note, and no change
    # to any other part of the decision.
    abandoned = decide_cancel_work_item(_cancel_command(), state)
    assert abandoned.result is WorkCancellationOutcome.ABANDONED
    assert abandoned.note is None
    assert abandoned.reason is WorkCancellationReason.REQUESTED

    # A failed cancel keeps the Agent's account on the fact, and reaches the
    # same phase through the same transition.
    failed = decide_cancel_work_item(
        _cancel_command(
            result=WorkCancellationOutcome.FAILED,
            note="both documented routes returned 404",
        ),
        state,
    )
    assert failed.result is WorkCancellationOutcome.FAILED
    assert failed.note == "both documented routes returned 404"
    cancelled = reduce_work_cancelled(state, failed)
    assert cancelled.require(WorkItemId("work-1")).phase is WorkPhase.CANCELLED
    assert (
        cancelled.require(WorkItemId("work-1")).phase
        is reduce_work_cancelled(state, abandoned).require(WorkItemId("work-1")).phase
    )


def test_a_cancelled_record_states_how_it_ended() -> None:
    """The outcome of a cancel reaches the WorkItem's record in current state."""

    state = _create(_create(WorkState(), "work-1"), "work-2")
    open_item = state.require(WorkItemId("work-1"))
    assert open_item.cancellation_outcome is None

    failed = reduce_work_cancelled(
        state,
        decide_cancel_work_item(
            _cancel_command(
                result=WorkCancellationOutcome.FAILED,
                note="both documented routes returned 404",
            ),
            state,
        ),
    )
    failed_item = failed.require(WorkItemId("work-1"))
    assert failed_item.cancellation_outcome is WorkCancellationOutcome.FAILED

    abandoned = reduce_work_cancelled(
        state,
        decide_cancel_work_item(_cancel_command(), state),
    )
    abandoned_item = abandoned.require(WorkItemId("work-1"))
    assert abandoned_item.cancellation_outcome is WorkCancellationOutcome.ABANDONED


def test_a_record_cancelled_before_it_stated_an_outcome_decodes() -> None:
    """A stored record without the field decodes with no stated outcome."""

    state = _create(WorkState(), "work-1")
    cancelled = reduce_work_cancelled(
        state,
        decide_cancel_work_item(
            _cancel_command(result=WorkCancellationOutcome.FAILED, note="tried"),
            state,
        ),
    ).require(WorkItemId("work-1"))
    stored = cancelled.model_dump(mode="json")
    del stored["cancellation_outcome"]

    decoded = WorkItemRecord.model_validate(stored)

    assert decoded.phase is WorkPhase.CANCELLED
    assert decoded.cancellation_outcome is None


@pytest.mark.parametrize(
    "note",
    [None, "", "   ", "\n\t "],
    ids=["omitted", "empty", "blank", "whitespace"],
)
def test_a_failed_cancel_without_a_note_is_admitted(note: str | None) -> None:
    """CANCEL-OUTCOME-002: the note is optional; a failed cancel settles."""

    failed = decide_cancel_work_item(
        _cancel_command(result=WorkCancellationOutcome.FAILED, note=note),
        _create(WorkState(), "work-1"),
    )
    assert failed.result is WorkCancellationOutcome.FAILED


def test_a_note_longer_than_its_bound_is_refused() -> None:
    """CANCEL-OUTCOME-002: the note is bounded rather than truncated."""

    over = "x" * (WORK_CANCELLATION_NOTE_CHARS + 1)
    with pytest.raises(WorkRefusal):
        decide_cancel_work_item(
            _cancel_command(result=WorkCancellationOutcome.FAILED, note=over),
            _create(WorkState(), "work-1"),
        )

    # The bound itself is admitted, and an abandoned cancel may carry a note
    # without being held to the failed rule.
    admitted = decide_cancel_work_item(
        _cancel_command(
            result=WorkCancellationOutcome.FAILED,
            note="y" * WORK_CANCELLATION_NOTE_CHARS,
        ),
        _create(WorkState(), "work-1"),
    )
    assert admitted.note == "y" * WORK_CANCELLATION_NOTE_CHARS


def test_agent_decomposition_sets_origin_and_revising_the_goal_leaves_it_fixed() -> (
    None
):
    """`decide_create_work_item` states its own origin; a later goal revision
    is orthogonal to provenance and must not move it."""

    state = _create(WorkState(), "work-1")
    assert state.require(WorkItemId("work-1")).origin is WorkItemOrigin.AGENT

    revised = reduce_work_updated(
        state,
        decide_update_work_item(
            UpdateWorkItem(
                work_item_id=WorkItemId("work-1"),
                goal="a completely different goal",
                message_id=MessageId("work-1-revised"),
                occurred_at=OccurredAt(2.0),
            ),
            state,
        ),
    )

    assert revised.require(WorkItemId("work-1")).goal == "a completely different goal"
    assert revised.require(WorkItemId("work-1")).origin is WorkItemOrigin.AGENT


@pytest.mark.parametrize("phase", [WorkPhase.COMPLETED, WorkPhase.CANCELLED])
def test_completion_refuses_nonactive_items_without_changing_them(
    phase: WorkPhase,
) -> None:
    state = WorkState(
        items=(
            WorkItemRecord(
                work_item_id=WorkItemId("item"),
                context_id=ContextId("context"),
                goal="Report",
                phase=phase,
            ),
        )
    )
    with pytest.raises(WorkRefusal):
        decide_complete_work_item(
            CompleteWorkItem(
                work_item_id=WorkItemId("item"),
                message_id=MessageId("complete"),
                occurred_at=OccurredAt(1),
            ),
            state,
        )
    assert state.require(WorkItemId("item")).phase is phase
    assert state.require(WorkItemId("item")).results == ()


def test_a_stored_start_of_an_active_item_replays_as_no_change() -> None:
    """Earlier builds stored a start right after each create; replay keeps it."""

    item = WorkItemRecord(
        work_item_id=WorkItemId("item"),
        context_id=ContextId("context"),
        goal="Report",
        phase=WorkPhase.ACTIVE,
    )
    state = WorkState(items=(item,))
    assert (
        reduce_work_started(state, WorkStarted(work_item_id=item.work_item_id)) == state
    )


def test_start_reopens_completed_work_but_not_cancelled_work() -> None:
    item = WorkItemRecord(
        work_item_id=WorkItemId("item"),
        context_id=ContextId("context"),
        goal="Report",
        phase=WorkPhase.COMPLETED,
    )
    state = WorkState(items=(item,))
    command = StartWorkItem(
        work_item_id=item.work_item_id,
        message_id=MessageId("start"),
        occurred_at=OccurredAt(1),
    )
    reopened = reduce_work_started(state, decide_start_work_item(command, state))
    assert reopened.require(item.work_item_id).phase is WorkPhase.ACTIVE
    cancelled = WorkState(
        items=(item.model_copy(update={"phase": WorkPhase.CANCELLED}),)
    )
    with pytest.raises(WorkRefusal):
        decide_start_work_item(command, cancelled)
    with pytest.raises(WorkRefusal):
        decide_update_work_item(
            UpdateWorkItem(
                work_item_id=item.work_item_id,
                goal="Changed",
                message_id=MessageId("update"),
                occurred_at=OccurredAt(2),
            ),
            state,
        )


def test_each_completion_snapshots_the_goal_and_done_when_it_fulfils() -> None:
    item_id = WorkItemId("report")
    active = WorkState(
        items=(
            WorkItemRecord(
                work_item_id=item_id,
                context_id=ContextId("context"),
                goal="Draft the report",
                done_when=("The draft exists.",),
                phase=WorkPhase.ACTIVE,
            ),
        )
    )

    def completion(identity: str) -> CompleteWorkItem:
        return CompleteWorkItem(
            work_item_id=item_id,
            message_id=MessageId(identity),
            occurred_at=OccurredAt(1),
            result=WorkResultInput(
                title="Report",
                resources=(
                    SubmittedResource(
                        resource_id=ResourceId(identity), name="report.md"
                    ),
                ),
            ),
        )

    first = decide_complete_work_item(completion("first"), active)
    completed = reduce_work_completed(active, first)
    reopen = StartWorkItem(
        work_item_id=item_id, message_id=MessageId("reopen"), occurred_at=OccurredAt(2)
    )
    reopened = reduce_work_started(completed, decide_start_work_item(reopen, completed))
    update = UpdateWorkItem(
        work_item_id=item_id,
        goal="Finalize the report",
        done_when=("The final report exists.",),
        message_id=MessageId("update"),
        occurred_at=OccurredAt(3),
    )
    changed = reduce_work_updated(reopened, decide_update_work_item(update, reopened))
    second = decide_complete_work_item(completion("second"), changed)
    assert first.result is not None and second.result is not None
    assert (first.result.goal, first.result.done_when) == (
        "Draft the report",
        ("The draft exists.",),
    )
    assert (second.result.goal, second.result.done_when) == (
        "Finalize the report",
        ("The final report exists.",),
    )

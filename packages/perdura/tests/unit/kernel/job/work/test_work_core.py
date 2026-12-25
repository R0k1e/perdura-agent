"""A WorkItem moves only as its phase allows, and keeps how each end went."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.row_commands import refuse
from helpers.work_item_grounding import grounding_refs
from helpers.work_rows import completes, held_item, work_item
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.resource_attachment import SubmittedResource
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancelled,
    WorkCompleted,
    WorkResultInput,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WORK_CANCELLATION_NOTE_CHARS,
    WorkCancellationReason,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.work.state import WorkRefusal, WorkTransitionError
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)


def _cancel(
    name: str = "work-1",
    message: str = "cancelled",
    **fields: object,
) -> CancelWorkItem:
    return CancelWorkItem.model_validate(
        {
            "work_item_id": WorkItemId(name),
            "reason": WorkCancellationReason.REQUESTED,
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(3.0),
            **fields,
        }
    )


def _update(message: str, **fields: object) -> UpdateWorkItem:
    return UpdateWorkItem.model_validate(
        {
            "work_item_id": WorkItemId("work-1"),
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(3.0),
            **fields,
        }
    )


def _reopen(message: str) -> StartWorkItem:
    return StartWorkItem(
        work_item_id=WorkItemId("work-1"),
        message_id=MessageId(message),
        occurred_at=OccurredAt(2.0),
    )


async def _store(tmp_path: Path, *rows: WorkItemRecord) -> ContextStore:
    return await open_context_store(tmp_path / "domain.db", *rows)


async def _cancelled(store: ContextStore, command: CancelWorkItem) -> WorkCancelled:
    await store.run(
        WORK_COMMANDS, CANCEL_WORK, command, command_id=str(command.message_id)
    )
    found = await store.log.get(command.message_id)
    assert found is not None
    fact = found[2].data
    assert isinstance(fact, WorkCancelled)
    return fact


async def test_a_completed_item_refuses_a_cancel_and_names_what_it_allows(
    tmp_path: Path,
) -> None:
    store = await _store(tmp_path, work_item("work-1"))
    await store.run(
        WORK_COMMANDS, COMPLETE_WORK, completes("work-1", "done"), command_id="done"
    )

    with pytest.raises(WorkTransitionError) as error_info:
        await store.run(WORK_COMMANDS, CANCEL_WORK, _cancel(), command_id="cancel")

    assert error_info.value.phase is WorkPhase.COMPLETED
    assert error_info.value.trigger == "cancel"
    assert error_info.value.allowed_triggers == ("start",)
    assert (await held_item(store, "work-1")).phase is WorkPhase.COMPLETED
    await store.log.close()


async def test_a_cancel_carries_the_outcome_it_was_given(tmp_path: Path) -> None:
    """CANCEL-OUTCOME-002/003/007: the kernel's own rule and fact."""

    store = await _store(tmp_path, work_item("work-1"), work_item("work-2"))
    assert (await held_item(store, "work-1")).cancellation_outcome is None

    abandoned = await _cancelled(store, _cancel("work-1", "abandoned"))
    failed = await _cancelled(
        store,
        _cancel(
            "work-2",
            "failed",
            result=WorkCancellationOutcome.FAILED,
            note="both documented routes returned 404",
        ),
    )

    assert abandoned.result is WorkCancellationOutcome.ABANDONED
    assert abandoned.note is None
    assert abandoned.reason is WorkCancellationReason.REQUESTED
    assert failed.result is WorkCancellationOutcome.FAILED
    assert failed.note == "both documented routes returned 404"
    first = await held_item(store, "work-1")
    second = await held_item(store, "work-2")
    assert first.phase is second.phase is WorkPhase.CANCELLED
    assert first.cancellation_outcome is WorkCancellationOutcome.ABANDONED
    assert second.cancellation_outcome is WorkCancellationOutcome.FAILED
    await store.log.close()


def test_a_record_cancelled_before_it_stated_an_outcome_decodes() -> None:
    """A stored record without the field decodes with no stated outcome."""

    stored = work_item(
        "work-1",
        phase=WorkPhase.CANCELLED,
        cancellation_outcome=WorkCancellationOutcome.FAILED,
    ).model_dump(mode="json")
    del stored["cancellation_outcome"]

    decoded = WorkItemRecord.model_validate(stored)

    assert decoded.phase is WorkPhase.CANCELLED
    assert decoded.cancellation_outcome is None


@pytest.mark.parametrize(
    "note",
    [None, "", "   ", "\n\t "],
    ids=["omitted", "empty", "blank", "whitespace"],
)
async def test_a_failed_cancel_without_a_note_is_refused(
    tmp_path: Path, note: str | None
) -> None:
    """CANCEL-OUTCOME-002: a failed cancel with no account is refused."""

    store = await _store(tmp_path, work_item("work-1"))
    try:
        await refuse(
            store,
            WORK_COMMANDS,
            CANCEL_WORK,
            _cancel(result=WorkCancellationOutcome.FAILED, note=note),
            error=WorkRefusal,
            match="requires a note",
        )
        assert (await held_item(store, "work-1")).phase is WorkPhase.ACTIVE
    finally:
        await store.log.close()


async def test_a_note_longer_than_its_bound_is_refused(tmp_path: Path) -> None:
    """CANCEL-OUTCOME-002: the note is bounded rather than truncated."""

    store = await _store(tmp_path, work_item("work-1"))
    await refuse(
        store,
        WORK_COMMANDS,
        CANCEL_WORK,
        _cancel(
            result=WorkCancellationOutcome.FAILED,
            note="x" * (WORK_CANCELLATION_NOTE_CHARS + 1),
        ),
        error=WorkRefusal,
        match="exceeds",
    )

    # The bound itself is admitted.
    admitted = await _cancelled(
        store,
        _cancel(
            result=WorkCancellationOutcome.FAILED,
            note="y" * WORK_CANCELLATION_NOTE_CHARS,
        ),
    )
    assert admitted.note == "y" * WORK_CANCELLATION_NOTE_CHARS
    await store.log.close()


async def test_agent_decomposition_sets_origin_and_revising_the_goal_leaves_it_fixed(
    tmp_path: Path,
) -> None:
    """A create states its own origin; a later goal revision is orthogonal to
    provenance and must not move it."""

    store = await _store(tmp_path)
    await store.run(
        WORK_COMMANDS,
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=WorkItemId("work-1"),
            context_id=CONTEXT,
            goal="goal-work-1",
            initial_refs=grounding_refs(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(1.0),
        ),
        command_id="create",
    )
    assert (await held_item(store, "work-1")).origin is WorkItemOrigin.AGENT

    await store.run(
        WORK_COMMANDS,
        UPDATE_WORK,
        _update("revised", goal="a completely different goal"),
        command_id="revise",
    )

    revised = await held_item(store, "work-1")
    assert revised.goal == "a completely different goal"
    assert revised.origin is WorkItemOrigin.AGENT
    await store.log.close()


@pytest.mark.parametrize("phase", [WorkPhase.COMPLETED, WorkPhase.CANCELLED])
async def test_completion_refuses_nonactive_items_without_changing_them(
    tmp_path: Path, phase: WorkPhase
) -> None:
    store = await _store(tmp_path, work_item("work-1", phase=phase))

    await refuse(
        store,
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes("work-1", "complete"),
        error=WorkRefusal,
        match="trigger='complete'",
    )

    item = await held_item(store, "work-1")
    assert (item.phase, item.results) == (phase, ())
    await store.log.close()


async def test_each_completion_snapshots_the_goal_and_done_when_it_fulfils(
    tmp_path: Path,
) -> None:
    store = await _store(
        tmp_path,
        work_item("work-1", goal="Draft the report", done_when=("The draft exists.",)),
    )

    async def complete(identity: str) -> tuple[str, tuple[str, ...] | None]:
        await store.run(
            WORK_COMMANDS,
            COMPLETE_WORK,
            completes(
                "work-1",
                identity,
                result=WorkResultInput(
                    title="Report",
                    resources=(
                        SubmittedResource(
                            resource_id=ResourceId(identity), name="report.md"
                        ),
                    ),
                ),
            ),
            command_id=identity,
        )
        found = await store.log.get(MessageId(identity))
        assert found is not None
        fact = found[2].data
        assert isinstance(fact, WorkCompleted)
        assert fact.result is not None
        return fact.result.goal, fact.result.done_when

    first = await complete("first")
    await store.run(WORK_COMMANDS, START_WORK, _reopen("reopen"), command_id="reopen")
    await store.run(
        WORK_COMMANDS,
        UPDATE_WORK,
        _update(
            "update",
            goal="Finalize the report",
            done_when=("The final report exists.",),
        ),
        command_id="update",
    )
    second = await complete("second")

    assert first == ("Draft the report", ("The draft exists.",))
    assert second == ("Finalize the report", ("The final report exists.",))
    await store.log.close()

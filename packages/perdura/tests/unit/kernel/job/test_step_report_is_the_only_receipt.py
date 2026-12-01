"""The Step's own receipt: one item, to its own Run, in its own lane.

STEP-REPORT-006 and LANE-INHERITANCE-001 (a-step-reports-what-it-did-once),
narrowed by RECEIPT-001 (a-written-effect-comes-back-as-a-receipt).

A Step that prints, reaches a new Handle type and ends in a failure its Agent
can correct commits canonical facts that used to be that many mailbox items.
They are one item now. Two Step-scope facts are deliberately outside that
merge. `plugin.<name>.tool_result` keeps its own item and its own ownership
rule, so a tool the Step called still reaches its Run separately -- which is
what the operations below are here to show. What the Step wrote keeps its own
item too: `step.write_receipt` superseded the per-write projection this report
used to read, and carries a budgeted observation of every changed path rather
than a field.
"""

from __future__ import annotations

import pytest
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    RUN_ID,
    STEP_ID,
    continue_exit,
    execution_record,
    project_context_batch,
    recorded_step_batch,
    state_with_prior_run,
    tool_call,
    tool_operation,
)
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    SyscallName,
)
from perdura.abi.notice.message import Message
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.step_report import STEP_REPORT, StepReport
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_lane import (
    classify_inbox_lane,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import StepExitRecorded
from perdura.primitive.identities import (
    OperationId,
)

_OBSERVED_PATH = "/task/notes.md"


def _operations() -> OperationState:
    return OperationState(
        operations=(
            tool_operation(
                operation_id="op-show",
                tool_name="file.show",
                syscall_name=SyscallName("file.show"),
                result_value={"resolved_path": _OBSERVED_PATH},
            ),
            tool_operation(
                operation_id="op-1",
                tool_name="web.search",
                result_value={"hits": 2},
            ),
            tool_operation(
                operation_id="op-2",
                tool_name="web.request",
                result_value={"body": "..."},
            ),
        )
    )


def _batch(mode: StepMode = StepMode.NORMAL, *, failed: bool = True):
    state = state_with_prior_run(mode=mode)
    command = continue_exit(
        execution=execution_record(
            text_output="printed",
            tool_calls=(
                tool_call("k1", "web.search", {"q": "x"}),
                tool_call("k2", "web.request", {"url": "u"}),
            ),
        ).model_copy(
            update={
                "namespace_observation": StepNamespaceObservation(
                    functions=(),
                    handles=(),
                    variables=(),
                    variable_memory_total_bytes=0,
                )
            }
        ),
        failed=failed,
    ).model_copy(
        update={
            "namespace_handle_types": ("ShellInvocationHandle", "CodeHandle"),
            "captured_file_writes": (
                CapturedFileWrite(
                    operation_id=OperationId("op-write"),
                    op_name=FILE_WRITE_OP_OPEN_WRITE,
                    path=_OBSERVED_PATH,
                    before_status=WriteContentCaptureStatus.CAPTURED,
                    before_text="old",
                    after_status=WriteContentCaptureStatus.CAPTURED,
                    after_text="new",
                ),
            ),
        }
    )
    return state, recorded_step_batch(command, state, _operations())


def _inbox_after(batch: tuple[Message, ...], state: ContextState) -> ContextState:
    return project_context_batch(state, batch)


def test_one_step_that_did_everything_produces_one_mailbox_item() -> None:
    """The Step's own merged facts arrive as one delivery.

    The exit batch records first-reachable Handle types on `step.exit_recorded`.
    The report delivers that evidence to the Run. A tool result has its own
    Command. A write receipt requires a change inside the Run workspace,
    which this Command carries no workdir delta to establish.
    """

    state, batch = _batch()

    job = _inbox_after(batch, state)

    report_ids = frozenset(
        message.meta.id
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )
    delivered = frozenset(
        delivery.message_id
        for delivery in job.inbox.deliveries
        if delivery.run_id == RUN_ID
    )
    assert len(report_ids) == 1
    assert delivered == report_ids
    write_receipts = tuple(
        message
        for message in observations(batch)
        if message.meta.name == STEP_WRITE_RECEIPT
    )
    assert write_receipts == ()


def test_the_report_states_what_the_step_itself_produced() -> None:
    """Every Step-scope fact the report merged is in the one item.

    Stated as a relation against the batch rather than as literals: whatever
    first-reachable Handle types this exit committed, the report carries
    exactly those. The writes are not among them -- they are the write
    receipt's, minted in this same batch.
    """

    _state, batch = _batch()

    report = next(
        StepReport.model_validate(message.data)
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )
    committed_handle_types = next(
        message.data.first_reachable
        for message in batch
        if isinstance(message.data, StepExitRecorded)
    )
    assert (
        report.handles_now_reachable
        == committed_handle_types
        == ("CodeHandle", "ShellInvocationHandle")
    )
    assert report.text_output == "printed"
    write_fields = {"writes"}
    assert write_fields.isdisjoint(type(report).model_fields)


def test_no_other_task_in_the_job_receives_the_report() -> None:
    state, batch = _batch()

    job = _inbox_after(batch, state)

    assert frozenset(delivery.run_id for delivery in job.inbox.deliveries) == {RUN_ID}


@pytest.mark.parametrize(
    ("failed", "expected_wake"),
    [(True, True), (False, True)],
    ids=["failed-wakes", "completed-with-stdout-wakes"],
)
def test_the_report_wakes_its_task_only_when_the_step_did_not_complete(
    failed: bool,
    expected_wake: bool,
) -> None:
    """STEP-REPORT-006: stdout is an observation wake even on completion."""

    state, batch = _batch(failed=failed)

    job = _inbox_after(batch, state)

    wakes = tuple(
        context_input_wakes(
            job, delivery.message_id, context_message_registry(), run_id=delivery.run_id
        )
        for delivery in job.inbox.deliveries
        if delivery.run_id == RUN_ID
    )
    assert wakes == (expected_wake,)


@pytest.mark.parametrize(
    "mode",
    [StepMode.COMPRESSION, StepMode.MAINTENANCE],
    ids=["compression", "maintenance"],
)
def test_a_special_steps_report_is_classified_into_that_steps_own_lane(
    mode: StepMode,
) -> None:
    """LANE-INHERITANCE-001, derived from the report rather than from a name."""

    state, batch = _batch(mode=mode)

    job = _inbox_after(batch, state)
    definitions = context_message_registry()
    report_id = next(
        message.meta.id
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )

    assert (
        classify_inbox_lane(job, RUN_ID, report_id, definitions)
        is state.step(STEP_ID).mode
    )


@pytest.mark.parametrize(
    "mode",
    [StepMode.COMPRESSION, StepMode.MAINTENANCE],
    ids=["compression", "maintenance"],
)
def test_a_failed_special_step_leaves_nothing_pending_in_its_lane(
    mode: StepMode,
) -> None:
    """WAKE-002/WAKE-003: the round ends at the Step's own exit, whatever it was."""

    state, batch = _batch(mode=mode, failed=True)

    job = _inbox_after(batch, state)
    report_id = next(
        message.meta.id
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )

    assert (
        pending_inbox_ids_for_mode(
            job,
            job.run(RUN_ID),
            mode,
            pending_lane_from(context_message_registry()),
        )
        == ()
    )
    assert job.inbox.frame(report_id).meta.name == STEP_REPORT
    assert job.inbox.delivery(RUN_ID, report_id).phase is (
        RunInboxDeliveryPhase.CONSUMED
    )


def test_a_normal_steps_report_still_waits_for_the_next_normal_step() -> None:
    state, batch = _batch(mode=StepMode.NORMAL, failed=True)

    job = _inbox_after(batch, state)
    report_id = next(
        message.meta.id
        for message in observations(batch)
        if message.meta.name == STEP_REPORT
    )

    assert report_id in pending_inbox_ids_for_mode(
        job,
        job.run(RUN_ID),
        StepMode.NORMAL,
        pending_lane_from(context_message_registry()),
    )

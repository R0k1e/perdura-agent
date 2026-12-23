"""A receipt reaches its exact Run and never wakes that Run."""

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_execution import read_responsible
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    STEP_ID,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
)
from helpers.inbox_eligibility import message_is_inbox_eligible
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message, MessageMeta
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_check_receipt import (
    STEP_CHECK_RECEIPT,
    StepCheckReceipt,
)
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
    WriteReceiptCounts,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.inbox_projection import (
    resolve_run_delivery,
)
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)

_OTHER_RUN = RunId("other-invocation")


def _state() -> ContextState:
    state = state_with_active_step()
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=CONTEXT_ID,
            run_id=_OTHER_RUN,
            operation_id=OperationId("other-invocation"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


def _check_receipt_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("check-receipt-1"),
            name=STEP_CHECK_RECEIPT,
            source=SOURCE,
            at=OccurredAt(6),
        ),
        data=StepCheckReceipt(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=STEP_ID,
            lines=("verify ok 'rows': 3 items; non_empty",),
        ),
    )


def test_the_receipt_owner_is_eligible(receipt_message: Message) -> None:
    state = _state()
    definitions = context_message_registry()
    message = receipt_message
    assert (
        message_is_inbox_eligible(
            state, run_by_id(state, RUN_ID), SchemaVersion(1), message, definitions
        )
        is True
    )
    projected = project_context_batch(state, (message,))
    assert tuple(row.message_id for row in projected.inbox.pending(RUN_ID)) == (
        message.meta.id,
    )


def test_another_run_is_not_eligible(receipt_message: Message) -> None:
    state = _state()
    assert (
        message_is_inbox_eligible(
            state,
            run_by_id(state, _OTHER_RUN),
            SchemaVersion(1),
            receipt_message,
            context_message_registry(),
        )
        is False
    )


def test_a_parked_owner_is_not_woken_by_its_own_receipt(
    receipt_message: Message,
) -> None:
    state = _state()
    parked = project_context_batch(state, recorded_step_batch(exit_command(), state))
    assert run_by_id(parked, RUN_ID).phase is RunPhase.WAITING
    definitions = context_message_registry()
    message = receipt_message
    admission = resolve_run_delivery(
        parked, run_by_id(parked, RUN_ID), SchemaVersion(1), message, definitions
    )
    assert admission is not None
    projected = project_context_batch(parked, (message,))
    assert run_by_id(projected, RUN_ID).phase is RunPhase.WAITING
    assert tuple(row.message_id for row in projected.inbox.pending(RUN_ID)) == (
        message.meta.id,
    )
    assert (
        next_step_wake_message_ids(
            projected,
            run_by_id(projected, RUN_ID),
            pending_lane_from(definitions),
            definitions,
        )
        == ()
    )


def _write_receipt_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("write-receipt-1"),
            name=STEP_WRITE_RECEIPT,
            source=SOURCE,
            at=OccurredAt(6),
        ),
        data=StepWriteReceipt(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=STEP_ID,
            receipt=WriteReceiptProjection(
                counts=WriteReceiptCounts(
                    changed_total=1, by_kind=WriteReceiptKindCounts(text=1)
                ),
                changed=(
                    WriteReceiptEntry(
                        path="out/report.md",
                        kind=WriteReceiptEntryKind.TEXT,
                        size_bytes=12,
                        observed_by=WriteReceiptObservationSource.CAPTURE,
                    ),
                ),
            ),
        ),
    )


@pytest.fixture(
    params=(_check_receipt_message, _write_receipt_message), ids=("check", "write")
)
def receipt_message(request: pytest.FixtureRequest) -> Message:
    return request.param()

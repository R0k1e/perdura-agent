"""One finished Operation for each file code touched, in the order it touched them."""

from __future__ import annotations

from helpers.captured_file_history import (
    CAPTURE_CONTEXT,
    CAPTURE_RUN,
    capture_step,
    captured_reads,
)
from perdura.abi.execution.syscall import OperationOutcome, StepOperationOrigin
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId


def test_every_capture_becomes_one_finished_operation_in_order() -> None:
    captures = captured_reads(7, 5)
    origin = StepOperationOrigin(step_id=capture_step(7))

    records = captures.records(
        context_id=CAPTURE_CONTEXT,
        run_id=CAPTURE_RUN,
        origin=origin,
        anchor=MessageMeta(
            name=parse_message_name("run.step_exit_recorded"),
            id=MessageId("exit-7"),
            at=OccurredAt(7.0),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("capture-history"),
            ),
        ),
    )

    assert [record.operation_id for record in records] == [
        read.operation_id for read in captures.reads
    ]
    assert {
        (record.origin.step_id, record.outcome, record.terminal_at)
        for record in records
    } == {(origin.step_id, OperationOutcome.SUCCEEDED, 7.0)}

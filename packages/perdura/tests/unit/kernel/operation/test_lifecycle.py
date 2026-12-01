from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.lifecycle import (
    transition_operation,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)


def _committed() -> OperationRecord:
    return OperationRecord(
        operation_id=OperationId("operation-1"),
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("shell.execute"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"command": "pwd"},
        ),
        request_message_id=MessageId("request-message"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )


def _failed(executing: OperationRecord, summary: str) -> OperationRecord:
    return transition_operation(
        executing,
        OperationPhase.SETTLED,
        message_id=MessageId("failure-message"),
        occurred_at=OccurredAt(2.0),
        outcome=OperationOutcome.FAILED,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("failed"),
            developer=DeveloperDiagnostic(summary=summary),
            agent_sentence=summary,
            details={},
        ),
    )


@given(summary=st.text(min_size=1).filter(lambda value: bool(value.strip())))
def test_identical_terminal_transition_is_idempotent(summary: str) -> None:
    executing = transition_operation(
        _committed(),
        OperationPhase.EXECUTING,
    )
    failed = _failed(executing, summary)

    assert _failed(failed, summary) == failed


def test_conflicting_terminal_transition_reports_full_identity() -> None:
    executing = transition_operation(
        _committed(),
        OperationPhase.EXECUTING,
    )
    failed = _failed(executing, "first")

    with pytest.raises(
        ValueError,
        match=r"operation-1.*context-1.*run-1.*step-1.*deadline_at",
    ):
        _failed(failed, "different")


@pytest.mark.parametrize(
    "outcome",
    (OperationOutcome.SUCCEEDED, OperationOutcome.OUTCOME_UNKNOWN),
)
def test_request_that_never_executed_cannot_reach_an_effectful_outcome(
    outcome: OperationOutcome,
) -> None:
    with pytest.raises(ValueError, match="unreachable from this phase"):
        transition_operation(
            _committed(),
            OperationPhase.SETTLED,
            message_id=MessageId("terminal-message"),
            occurred_at=OccurredAt(2.0),
            outcome=outcome,
            result=SyscallResult(value=None),
        )

from __future__ import annotations

import pickle

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.source_version import SourceVersion, SourceVersionKind
from perdura.abi.execution.syscall import (
    AGENT_OPERATION_FAILURES,
    OPERATION_FAILURE_BY_OUTCOME,
    STALE_SOURCE,
    OperationFailed,
    OperationFailure,
    OperationOutcome,
    OperationOutcomeUnknown,
    OperationPhase,
    OperationRecord,
    StaleSource,
    StaleSourceDetails,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    operation_failure,
    operation_status_label,
    recorded_failure_outcome,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.lifecycle import transition_operation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from pydantic import ValidationError


def test_operation_id_is_an_opaque_identity() -> None:
    operation_id = OperationId("operation-1")

    assert operation_id == "operation-1"


def _operation_fields() -> dict[str, object]:
    return {
        "operation_id": OperationId("operation-1"),
        "context_id": ContextId("context-1"),
        "run_id": RunId("run-1"),
        "origin": StepOperationOrigin(step_id=StepId("step-1")),
        "request": SyscallRequest(
            name=SyscallName("model.infer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        "request_message_id": MessageId("request-message"),
        "requested_at": OccurredAt(1.0),
        "deadline_at": OccurredAt(30.0),
    }


def test_pending_operation_cannot_carry_a_terminal_clock() -> None:
    with pytest.raises(ValidationError, match="cannot contain outcome data"):
        OperationRecord(
            **_operation_fields(),
            phase=OperationPhase.REQUEST_COMMITTED,
            terminal_at=OccurredAt(2.0),
        )


def test_terminal_operation_requires_a_terminal_clock() -> None:
    with pytest.raises(ValidationError):
        OperationRecord(
            **_operation_fields(),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            terminal_message_id=MessageId("terminal-message"),
            result=SyscallResult(value=None),
        )


def test_a_settled_operation_reports_its_outcome_and_an_unsettled_one_its_phase() -> (
    None
):
    settled = OperationRecord(
        **_operation_fields(),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.TIMED_OUT,
        terminal_message_id=MessageId("terminal-message"),
        terminal_at=OccurredAt(2.0),
        error=SyscallError(
            category=SyscallErrorCategory.TIMEOUT,
            code=SyscallErrorCode("deadline_expired"),
            developer=DeveloperDiagnostic(summary="deadline expired"),
            agent_sentence="deadline expired",
            details=None,
        ),
    )
    unsettled = OperationRecord(
        **_operation_fields(),
        phase=OperationPhase.EXECUTING,
    )

    assert operation_status_label(settled) == "timed_out"
    assert operation_status_label(unsettled) == "executing"


def test_a_request_that_never_executed_cannot_have_succeeded() -> None:
    with pytest.raises(ValueError, match="unreachable from this phase"):
        transition_operation(
            OperationRecord(
                **_operation_fields(),
                phase=OperationPhase.REQUEST_COMMITTED,
            ),
            OperationPhase.SETTLED,
            message_id=MessageId("terminal-message"),
            occurred_at=OccurredAt(2.0),
            outcome=OperationOutcome.SUCCEEDED,
            result=SyscallResult(value=None),
        )


@pytest.mark.parametrize(
    "outcome",
    tuple(
        outcome
        for outcome in OperationOutcome
        if outcome is not OperationOutcome.SUCCEEDED
    ),
)
def test_every_failure_outcome_names_its_own_wire_member_and_exception(
    outcome: OperationOutcome,
) -> None:
    error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_failed"),
        developer=DeveloperDiagnostic(summary="provider failed"),
        agent_sentence="provider failed",
        details=None,
    )

    recorded = recorded_failure_outcome(outcome, error)
    failure = operation_failure(outcome, error)

    assert recorded.kind is outcome
    assert failure.error == error
    assert type(failure) in AGENT_OPERATION_FAILURES


def test_the_agent_visible_failure_types_are_exactly_the_wire_mapping() -> None:
    named = frozenset(
        failure_type for _, failure_type in OPERATION_FAILURE_BY_OUTCOME.values()
    )

    assert frozenset(AGENT_OPERATION_FAILURES) == named | {
        OperationFailure,
        StaleSource,
    }
    assert len(named) == len(OPERATION_FAILURE_BY_OUTCOME)
    assert OperationOutcomeUnknown in named


def test_a_stale_source_failure_names_the_source_and_both_versions() -> None:
    read = SourceVersion(kind=SourceVersionKind.ETAG, value='"one"')
    error = SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=STALE_SOURCE,
        developer=DeveloperDiagnostic(summary="changed"),
        agent_sentence="changed",
        expected=True,
        details=StaleSourceDetails(reference="/work/bill.txt", read=read).model_dump(
            mode="json"
        ),
    )

    failure = pickle.loads(
        pickle.dumps(operation_failure(OperationOutcome.FAILED, error))
    )

    assert isinstance(failure, StaleSource)
    assert isinstance(failure, OperationFailed)
    assert (failure.reference, failure.read, failure.current) == (
        "/work/bill.txt",
        read,
        None,
    )


def test_a_succeeded_outcome_carries_a_value_rather_than_a_failure() -> None:
    error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_failed"),
        developer=DeveloperDiagnostic(summary="provider failed"),
        agent_sentence="provider failed",
        details=None,
    )

    with pytest.raises(ValueError, match="carry a result rather than an error"):
        recorded_failure_outcome(OperationOutcome.SUCCEEDED, error)
    with pytest.raises(ValueError, match="carries a value rather than a failure"):
        operation_failure(OperationOutcome.SUCCEEDED, error)

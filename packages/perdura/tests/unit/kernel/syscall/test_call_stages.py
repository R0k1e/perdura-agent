"""What each stage of a call makes of its row, and which stages may follow."""

from __future__ import annotations

import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    OperationEnd,
    RecordOperation,
    RecordSyscallAuthorization,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.stages import operation_stages
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_CALL = OperationId("operation-1")
_DONE = OperationEnd(outcome=OperationOutcome.SUCCEEDED, result=SyscallResult(value=0))
_FAILED = OperationEnd(
    outcome=OperationOutcome.FAILED,
    error=SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("provider_failed"),
        developer=DeveloperDiagnostic(summary="provider failed"),
        agent_sentence="provider failed",
        details={},
    ),
)


def _after(
    held: NativeOperationRecord | None, *, at: float = 1.0, **stages: object
) -> NativeOperationRecord:
    """The row after one commit that writes these stages."""

    command = RecordOperation.model_validate(
        {
            "operation_id": _CALL if held is None else held.operation_id,
            "occurred_at": at,
            **stages,
        }
    )
    *_, (_fact, row) = operation_stages(command, held)
    return row


def _requested(
    *,
    identity: OperationId = _CALL,
    name: str = "shell.execute",
    at: float = 1.0,
) -> NativeOperationRecord:
    request = RecordSyscallRequest(
        host_handle_source_operation_id=None,
        operation_id=identity,
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments={"command": "pwd"},
        ),
        message_id=MessageId("request-message"),
        occurred_at=OccurredAt(at),
        deadline_at=OccurredAt(30.0),
    )
    return _after(None, operation_id=identity, request=request)


def _executing(held: NativeOperationRecord) -> NativeOperationRecord:
    return _after(
        held,
        started=RecordSyscallExecutionStarted(
            operation_id=held.operation_id,
            message_id=MessageId("execution-message"),
            occurred_at=OccurredAt(1.5),
        ),
    )


def _ended(
    held: NativeOperationRecord | None, end: OperationEnd, *, at: float = 1.0
) -> NativeOperationRecord:
    return _after(held, at=at, end=end, end_message_id=MessageId("end-message"))


def _noted(
    held: NativeOperationRecord, card: str, state: OperationAuthorizationState
) -> NativeOperationRecord:
    return _after(
        held,
        authorization=RecordSyscallAuthorization(
            operation_id=held.operation_id,
            authorization=OperationAuthorization(
                state=state, request_message_ids=(MessageId(card),), goal_epoch=0
            ),
            message_id=MessageId(f"authorization-{card}-{state.value}"),
            occurred_at=OccurredAt(1.0),
        ),
    )


def test_a_call_names_the_facts_that_asked_for_it_and_ended_it() -> None:
    ended = _ended(_executing(_requested()), _DONE)

    assert ended.outcome is OperationOutcome.SUCCEEDED
    assert ended.request_message_id == MessageId("request-message")
    assert ended.terminal_message_id == MessageId("end-message")


def test_the_limit_of_a_handles_work_counts_from_its_start() -> None:
    started = _after(
        _requested(at=1.0),
        started=RecordSyscallExecutionStarted(
            operation_id=_CALL,
            message_id=MessageId("execution-message"),
            occurred_at=OccurredAt(41.0),
            returned_handle=True,
            limit_seconds=120.0,
        ),
    )

    assert (started.requested_at, started.deadline_at) == (1.0, 161.0)
    assert started.limit_seconds == 120.0


def test_a_call_is_requested_once_and_ends_once() -> None:
    requested = _requested()
    with pytest.raises(ValueError, match="duplicate request"):
        _after(
            requested,
            request=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=_CALL,
                context_id=requested.context_id,
                run_id=requested.run_id,
                origin=requested.origin,
                request=requested.request,
                message_id=requested.request_message_id,
                occurred_at=requested.requested_at,
                deadline_at=None,
            ),
        )
    with pytest.raises(ValueError, match="conflicting settlement"):
        _ended(_ended(_executing(requested), _DONE), _FAILED)


def test_an_end_requires_its_call() -> None:
    with pytest.raises(ValueError, match="no prior request"):
        _ended(None, _DONE)


@pytest.mark.parametrize("end", [_DONE, _FAILED])
def test_a_call_carries_the_time_of_its_request_and_of_its_end(
    end: OperationEnd,
) -> None:
    # The only id a Step's model request is admitted under.
    decision = OperationId(
        derive_operation_id(
            step_id="step-1", operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )
    requested = _requested(identity=decision, name="model.infer", at=10.0)
    assert (requested.requested_at, requested.terminal_at) == (10.0, None)

    ended = _ended(_executing(requested), end, at=12.5)

    assert (ended.requested_at, ended.terminal_at) == (10.0, 12.5)


def test_a_steps_model_request_carries_the_id_of_its_decision() -> None:
    with pytest.raises(ValueError, match="derived from its Step"):
        _requested(name="model.infer")


def test_a_later_card_replaces_a_grant_before_the_effect_starts() -> None:
    awaiting = OperationAuthorizationState.AWAITING
    requested = _requested()
    granted = _noted(
        _noted(requested, "card-1", awaiting),
        "card-1",
        OperationAuthorizationState.GRANTED,
    )
    replaced = _noted(granted, "card-2", awaiting)

    assert replaced.phase is OperationPhase.REQUEST_COMMITTED
    assert replaced.authorization is not None
    assert replaced.authorization.state is awaiting
    assert replaced.authorization.request_message_ids == (MessageId("card-2"),)

    with pytest.raises(ValueError, match="note conflicts"):
        _noted(granted, "card-1", awaiting)
    with pytest.raises(ValueError, match="before the effect"):
        _noted(_executing(requested), "card-1", awaiting)


def test_a_second_execution_start_is_an_illegal_transition() -> None:
    with pytest.raises(ValueError, match="illegal transition"):
        _executing(_executing(_requested()))

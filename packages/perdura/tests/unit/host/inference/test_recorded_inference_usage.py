"""Behavior of reading recorded inference usage back out of a Context."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial

import pytest
from helpers.history_rows import HeldRows
from helpers.long_context_history import long_context
from helpers.mock_provider import execute_python_completion
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelCompletion,
    ProviderAttempt,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.usage import (
    RecordedRequest,
    spend_of,
    total_usage,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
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

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_OTHER_RUN_ID = RunId("run-1")
_BASE_STATE = long_context(runs=2, steps_per_run=4, messages_per_run=0).state


def _completion(*, input_tokens: int, cost: float, basis: CostBasis) -> ModelCompletion:
    return execute_python_completion(
        "Recording usage.",
        "value = 1",
        usage=UsageMetrics(
            input_tokens=input_tokens,
            cached_input_tokens=0,
            output_tokens=10,
            total_tokens=input_tokens + 10,
            total_cost=cost,
            cost_basis=basis,
        ),
    )


def _operation(
    index: int,
    *,
    run_id: RunId = _RUN_ID,
    input_tokens: int = 100,
    cost: float = 0.0,
    basis: CostBasis = CostBasis.NONE,
    outcome: OperationOutcome = OperationOutcome.SUCCEEDED,
    name: str = MODEL_INFER_SYSCALL,
    failure_usage: UsageMetrics | None = None,
    prior_attempts: tuple[ProviderAttempt, ...] = (),
    provider_called: bool = False,
    code: str = "provider_failure",
) -> NativeOperationRecord:
    completion = _completion(input_tokens=input_tokens, cost=cost, basis=basis)
    step_id = StepId(f"{run_id}:step-{index}")
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(
            derive_operation_id(
                step_id=str(step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=_CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=name, result_authority=MessageAuthority.RUNTIME, arguments={}
        ),
        request_message_id=MessageId(f"decision-{run_id}-{index}-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.SETTLED,
        outcome=outcome,
        terminal_message_id=MessageId(f"decision-{run_id}-{index}-terminal"),
        terminal_at=OccurredAt(2.0),
        result=(
            SyscallResult(value=completion.model_dump(mode="json"))
            if outcome is OperationOutcome.SUCCEEDED
            else None
        ),
        error=(
            None
            if outcome is OperationOutcome.SUCCEEDED
            else SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(code),
                developer=DeveloperDiagnostic(summary="inference failed"),
                agent_sentence="inference failed",
                details=None,
                usage=failure_usage,
                prior_attempts=prior_attempts,
                provider_called=provider_called,
            )
        ),
    )


def _state(*operations: NativeOperationRecord) -> ContextState:
    snapshot = _BASE_STATE.model_dump(mode="python")
    snapshot["operations"] = NativeOperationState(operations=operations)
    return ContextState.model_validate(snapshot)


_BILLED = UsageMetrics(input_tokens=100, output_tokens=10, total_tokens=110)


def _requests(
    state: ContextState, inference_id: InferenceAddress | None = None
) -> tuple[RecordedRequest, ...]:
    """The model requests the rows hold once this released work is upgraded."""

    return HeldRows.of(upgraded_state(state)).ask(
        partial(recorded_requests, inference_id=inference_id)
    )


def _measured(requests: Iterable[RecordedRequest]) -> UsageMetrics:
    return total_usage(
        tuple(
            call.usage
            for request in requests
            for call in request.calls
            if call.usage is not None
        )
    )


def test_every_settled_inference_counts_what_its_provider_calls_measured() -> None:
    state = _state(
        _operation(0),
        _operation(
            1,
            outcome=OperationOutcome.FAILED,
            failure_usage=_BILLED,
            prior_attempts=(
                ProviderAttempt(code=ProviderErrorCode.EMPTY_COMPLETION, usage=_BILLED),
                ProviderAttempt(code=ProviderErrorCode.EMPTY_COMPLETION, usage=_BILLED),
            ),
            provider_called=True,
        ),
        _operation(2, outcome=OperationOutcome.FAILED),
        _operation(3, name="fs.read"),
    )

    requests = _requests(state)

    assert {request.inference_id for request in requests} == {str(_RUN_ID)}
    assert tuple(len(request.calls) for request in requests) == (1, 3, 0)
    assert all(call.failed for call in requests[1].calls)
    assert requests[1].calls[-1].usage == _BILLED
    assert _measured(requests[2:]) == UsageMetrics()
    total = _measured(requests)
    assert total.input_tokens == 400
    assert total.output_tokens == 40


def test_a_context_counts_its_failed_calls_and_states_them_apart() -> None:
    requests = _requests(
        _state(
            _operation(0),
            _operation(
                1,
                outcome=OperationOutcome.FAILED,
                failure_usage=_BILLED,
                prior_attempts=(ProviderAttempt(code=ProviderErrorCode.TIMEOUT),),
                provider_called=True,
                code=ProviderErrorCode.EMPTY_COMPLETION.value,
            ),
            _operation(0, run_id=_OTHER_RUN_ID),
        )
    )

    spend = spend_of(call for request in requests for call in request.calls)

    assert spend.model_calls == 4
    assert spend.usage.input_tokens == 300
    assert spend.unmeasured_calls == 1
    assert spend.failed.call_count == 2
    assert spend.failed.unmeasured_call_count == 1
    assert spend.failed.input_tokens == 100
    reasons = {row.reason: row.call_count for row in spend.failed.by_reason}
    assert reasons == {
        ProviderErrorCode.TIMEOUT: 1,
        ProviderErrorCode.EMPTY_COMPLETION: 1,
    }


def test_a_retried_prompt_is_measured_once_for_the_characters_per_token_ratio() -> None:
    succeeded = _operation(0)
    completion = ModelCompletion.model_validate(succeeded.succeeded_result.value)
    retried = succeeded.model_copy(
        update={
            "result": SyscallResult(
                value=completion.model_copy(
                    update={
                        "prior_attempts": (
                            ProviderAttempt(
                                code=ProviderErrorCode.EMPTY_COMPLETION,
                                usage=completion.usage,
                            ),
                        )
                    }
                ).model_dump(mode="json")
            )
        }
    )

    (request,) = _requests(_state(retried))

    assert request.calls[-1].usage == completion.usage
    assert _measured((request,)).input_tokens == 2 * (
        completion.usage.input_tokens or 0
    )


def test_usage_is_attributed_to_the_run_that_spent_it() -> None:
    state = _state(
        _operation(0, input_tokens=100),
        _operation(0, run_id=_OTHER_RUN_ID, input_tokens=700),
    )

    own = _measured(_requests(state, InferenceAddress(str(_RUN_ID))))

    assert own.input_tokens == 100


def test_a_run_reports_the_cost_its_inferences_recorded() -> None:
    state = _state(
        _operation(0, cost=0.5, basis=CostBasis.ESTIMATED),
        _operation(1, cost=0.25, basis=CostBasis.ESTIMATED),
    )

    total = _measured(_requests(state, InferenceAddress(str(_RUN_ID))))

    assert total.total_cost == 0.75
    assert total.cost_basis is CostBasis.ESTIMATED


def test_usage_scenario_001_recorded_step_usage_round_trips_none_not_zero() -> None:
    """An unreported component stays None through a recorded inference."""
    completion = execute_python_completion(
        "Recording unused usage.",
        "value = 1",
        usage=UsageMetrics(),
    )
    step_id = StepId(f"{_RUN_ID}:step-0")
    operation = NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(
            derive_operation_id(
                step_id=str(step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("decision-none-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("decision-none-terminal"),
        terminal_at=OccurredAt(2.0),
        result=SyscallResult(value=completion.model_dump(mode="json")),
    )
    state = _state(operation)

    (request,) = _requests(state)
    (call,) = request.calls
    recorded_usage = call.usage
    assert recorded_usage is not None
    assert recorded_usage.input_tokens is None
    assert recorded_usage.output_tokens is None
    assert recorded_usage.total_tokens is None
    assert recorded_usage.cached_input_tokens is None
    assert recorded_usage.reasoning_tokens is None


def test_reading_a_terminal_clock_off_a_pending_operation_is_refused() -> None:
    """The clock only exists once the operation ends; readers must not guess."""
    step_id = StepId(f"{_RUN_ID}:step-0")
    pending = NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(
            derive_operation_id(
                step_id=str(step_id),
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("decision-pending-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )

    with pytest.raises(ValueError, match="unsettled operation"):
        _ = pending.terminal_clock
    with pytest.raises(ValueError, match="did not succeed"):
        _ = pending.succeeded_result

"""A Context state whose running CodeRun made one recorded call."""

from dataclasses import replace

from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.abi.json import JsonObject
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunSubmission,
    ContextInferenceOrigin,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.python_values import encoded_python_value

CODE_CLAIM = MessageId("code-claim")
CODE_RUN = CodeRunId("code-run")


def code_call(
    boundary: NativeRunOperationBoundary,
    name: str,
    arguments: JsonObject | None = None,
    *,
    operation_id: OperationId,
    phase: OperationPhase = OperationPhase.REQUEST_COMMITTED,
) -> NativeOperationRecord:
    """Record one call of a running CodeRun, submitted by the boundary's own Run."""

    executor = boundary.executor(name, arguments or {}, operation_id=operation_id)
    recorded = boundary.state.operations.require(operation_id).model_copy(
        update={
            "run_id": None,
            "origin": CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
            "phase": phase,
        }
    )
    boundary.state = with_operation(
        with_running_code(boundary.state, run_id=executor.run_id), recorded
    )
    return recorded


def code_executor(
    boundary: NativeRunOperationBoundary,
    name: str,
    arguments: JsonObject | None = None,
    *,
    operation_id: OperationId,
    phase: OperationPhase = OperationPhase.REQUEST_COMMITTED,
) -> RunOwnedOperationExecutor:
    """The executor of one recorded call that a running CodeRun made."""

    recorded = code_call(
        boundary, name, arguments, operation_id=operation_id, phase=phase
    )
    return replace(
        boundary.template,
        contexts=boundary,
        access=boundary,
        commands=boundary,
        origin_run_id=None,
        origin_step_id=None,
        operation_id=operation_id,
        operation_origin=recorded.origin,
        clock=lambda: OccurredAt(10),
    )


def with_operation(state: ContextState, record: NativeOperationRecord) -> ContextState:
    return state.model_copy(
        update={
            "operations": state.operations.model_copy(
                update={
                    "operations": tuple(
                        record if item.operation_id == record.operation_id else item
                        for item in state.operations.operations
                    )
                }
            )
        }
    )


def with_running_code(state: ContextState, *, run_id: RunId) -> ContextState:
    context_id = state.record.context_id
    return state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "pending": (
                        CodeRunSubmission(
                            code_run_id=CODE_RUN,
                            context_id=context_id,
                            canonical_code="pass",
                            inputs=CodeRuntimePreparation(
                                args=encoded_python_value({})
                            ),
                            inference_origin=ContextInferenceOrigin(
                                run_id=run_id,
                                operation_id=OperationId("inference"),
                                input_message_id=MessageId("request"),
                            ),
                        ),
                    ),
                    "running": (
                        CodeRunClaim(
                            code_run_id=CODE_RUN,
                            context_id=context_id,
                            claim_id=CODE_CLAIM,
                        ),
                    ),
                }
            )
        }
    )

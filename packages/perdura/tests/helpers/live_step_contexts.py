"""Build one kernel context per syscall, as a CodeRun's own calls receive."""

from collections.abc import Callable

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_owned_operations import RunOwnedOperationPort
from perdura.abi.execution.syscall import OperationOrigin, SyscallRequest
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.primitive.identities import OperationId, StepId


def live_step_contexts(
    *,
    run_owned_operation_builder: Callable[..., RunOwnedOperationPort],
    **fields: object,
) -> Callable[..., LiveStepKernelContext]:
    """A fresh context per request over the same fixed capabilities."""

    def build(
        *,
        request: SyscallRequest,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        step_id: StepId | None,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> LiveStepKernelContext:
        return LiveStepKernelContext(
            step_id=step_id,
            operation_id=operation_id,
            operation_origin=operation_origin,
            request=request,
            deadline=deadline,
            step_index=step_index,
            run_owned_operations=run_owned_operation_builder(
                operation_id=operation_id,
                operation_origin=operation_origin,
                step_id=step_id,
                deadline=deadline,
            ),
            **fields,
        )

    return build

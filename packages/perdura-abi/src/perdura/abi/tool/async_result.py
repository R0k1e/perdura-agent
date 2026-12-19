"""Unified agent-facing asynchronous OperationRecord result surface."""

from __future__ import annotations

from collections.abc import Generator, Mapping

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.python_value import PythonValueTransfer
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationResult,
    RecordedSyscallSuccess,
    operation_failure,
)
from perdura.abi.tool.handle import (
    BaseHandle,
    ResultCapability,
    mark_result,
)
from perdura.abi.tool.handle_status import ResultState
from perdura.abi.tool.results import KernelError
from pydantic import TypeAdapter


class HandleResultUnavailable(KernelError):
    """A Handle cannot name the result it would be awaited for."""


class InteractionHandleError(KernelError):
    """An interaction descriptor cannot resolve against its owning Job state."""


class InteractionDeliveryFailed(KernelError):
    """An interaction request cannot receive an answer after delivery failed."""


_OPERATION_RESULT = TypeAdapter(OperationResult)

# How an operation ended decides what its result capability reports. An
# operation stopped on purpose - cancelled, or killed at its deadline - owes the
# reader nothing; every other ending produced a result, and a failing result is
# still a result the completion carries. Enumerated so a new outcome cannot
# silently fall through to the wrong prescription.
_RESULT_STATE_BY_OUTCOME: Mapping[OperationOutcome, ResultState] = {
    OperationOutcome.SUCCEEDED: ResultState.COMPLETED,
    OperationOutcome.FAILED: ResultState.COMPLETED,
    OperationOutcome.OUTCOME_UNKNOWN: ResultState.COMPLETED,
    OperationOutcome.TIMED_OUT: ResultState.CANCELLED,
    OperationOutcome.CANCELLED: ResultState.CANCELLED,
}
if _RESULT_STATE_BY_OUTCOME.keys() != set(OperationOutcome):
    raise ValueError(
        "async_result: every OperationOutcome needs a result state; "
        f"mapped={sorted(_RESULT_STATE_BY_OUTCOME)!r} "
        f"outcomes={sorted(OperationOutcome)!r}"
    )


def result_state_for_operation_outcome(
    outcome: OperationOutcome | None,
) -> ResultState:
    """Project one durable Operation ending onto its result capability."""

    if outcome is None:
        return ResultState.PENDING
    return _RESULT_STATE_BY_OUTCOME[outcome]


class AsyncResultMixin(ResultCapability):
    """``await handle`` waits for the Operation's terminal result.

    The wait is its own read of the Operation: cancelling the awaiting
    coroutine, or an ``asyncio.timeout`` around it, ends only that read and
    leaves the Operation running. ``await handle.cancel()`` stops the work.
    """

    def __await__(self) -> Generator[object, None, object]:
        return self._await_result().__await__()

    async def _await_result(self) -> object:
        if not isinstance(self, BaseHandle):
            raise TypeError("Async result waiting requires a Handle")
        operation_id = getattr(self, "operation_id", None)
        if not isinstance(operation_id, str) or not operation_id:
            raise HandleResultUnavailable(
                "Handle has no operation_id to await; "
                f"handle_type={type(self).__qualname__!r}"
            )
        value = await read_async_result(self, operation_id=operation_id)
        return type(self).result_value(value)


async def read_async_result(handle: BaseHandle, *, operation_id: str) -> object:
    """Wait for a Handle's committed terminal result and return or raise it.

    The read is one syscall of its own, separate from the Operation it reads,
    so cancelling the waiter cancels only the read.
    """
    ctx = get_sandbox_ctx()
    request: dict[str, object] = {
        "operation_id": operation_id,
        "settle_seconds": None,
    }
    owner_context_id = handle._result_owner_context_id
    owner_run_id = handle._result_owner_run_id
    source_operation_id = handle._result_source_operation_id
    if any(
        value is not None
        for value in (owner_context_id, owner_run_id, source_operation_id)
    ):
        if (
            owner_context_id is None
            or owner_run_id is None
            or source_operation_id is None
        ):
            raise HandleResultUnavailable(
                "Run-returned Handle is missing its exact owner provenance"
            )
        request.update(
            {
                "result_owner_context_id": str(owner_context_id),
                "result_owner_run_id": str(owner_run_id),
                "result_source_operation_id": str(source_operation_id),
            }
        )
    result = await ctx.sys_call("operation.result.read", request)
    outcome = _OPERATION_RESULT.validate_python(result)
    if outcome is None:
        raise HandleResultUnavailable(
            "The Operation ended without a readable result; "
            f"operation_id={operation_id!r}"
        )
    mark_result(handle, result_state_for_operation_outcome(outcome.kind))
    if isinstance(outcome, RecordedSyscallSuccess):
        result_value = outcome.result.value
        if isinstance(result_value, dict) and "shared_memory_uid" in result_value:
            return await ctx.import_python_value(
                PythonValueTransfer.model_validate(result_value)
            )
        return result_value
    raise operation_failure(outcome.kind, outcome.error)


__all__ = [
    "AsyncResultMixin",
    "HandleResultUnavailable",
    "InteractionDeliveryFailed",
    "InteractionHandleError",
    "read_async_result",
    "result_state_for_operation_outcome",
]

"""Unified agent-facing asynchronous OperationRecord result surface."""

from __future__ import annotations

from collections.abc import Generator, Mapping
from contextvars import ContextVar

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
    HandleTool,
    ResultCapability,
    mark_result,
)
from perdura.abi.tool.handle_status import ResultState
from perdura.abi.tool.results import KernelError
from perdura.abi.tool.taught_passage import TaughtPassage, without_withdrawn_passages
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class PendingHandleReference(BaseModel):
    """The one structured name of a Handle whose result was not ready.

    Carried by the ``HandleNotReady`` a read raised, so the exception names
    the same Handle the ``[Handles]`` row and its later ``handle.ready`` do.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str = Field(min_length=1)
    operation_id: OperationId = Field(min_length=1)


class HandleNotReady(KernelError):
    """An asynchronous Handle has no durable terminal result yet.

    ``handle`` names the pending Handle when the read had one to name. A
    structurally unreadable Handle and an unanswered interaction carry none,
    and an uncaught one of those stays an ordinary Step failure.
    """

    def __init__(
        self,
        *args: object,
        handle: PendingHandleReference | None = None,
    ) -> None:
        super().__init__(*args)
        self.handle = handle

    @property
    def agent_sentence(self) -> str:
        return str(self)


class InteractionHandleError(KernelError):
    """An interaction descriptor cannot resolve against its owning Job state."""


class InteractionDeliveryFailed(KernelError):
    """An interaction request cannot receive an answer after delivery failed."""


_OPERATION_RESULT = TypeAdapter(OperationResult)
_AWAITED_HANDLE: ContextVar[BaseHandle | None] = ContextVar(
    "awaited_result_handle", default=None
)

# Agent Step get() event-waits this long on the Operation subscription, then
# returns the current record even if it is still pending.
AGENT_STEP_SETTLE_SECONDS = 5.0

# Clauses that teach a completion wake or a bare suspend. A run that withdraws
# work replaces them with deadline suspend and a user message. The full text
# is unchanged while work is held.
_ARRIVES_AS_HANDLE_READY = "its result arrives as a handle.ready item. "
_END_WITH_BARE_SUSPEND = "or end the Step with await suspend(). "
_BOUND_THE_PARK_ON_A_WORK_ITEM = (
    "With an active WorkItem, register item.wait(target, timeout=...) first, "
    "then await suspend(). "
)
PENDING_GET_TAUGHT_PASSAGES = (
    TaughtPassage(
        module="work",
        passage=_ARRIVES_AS_HANDLE_READY,
        replacement="completion does not start the next Step. ",
    ),
    TaughtPassage(
        module="work",
        passage=_END_WITH_BARE_SUSPEND,
        replacement=(
            "or continue with await suspend(timeout=...) or a message, then "
            "read this Handle. "
        ),
    ),
    TaughtPassage(module="work", passage=_BOUND_THE_PARK_ON_A_WORK_ITEM),
)

_PENDING_GET_GUIDANCE = (
    "This Handle is not ready; "
    f"{_ARRIVES_AS_HANDLE_READY}"
    "You can do other work in this Step, "
    f"{_END_WITH_BARE_SUSPEND}"
    f"{_BOUND_THE_PARK_ON_A_WORK_ITEM}"
)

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


def pending_handle_message(
    _operation_id: str, *, withdrawn_modules: frozenset[str]
) -> str:
    """What a ``HandleNotReady`` for a pending Operation tells the Agent."""

    return without_withdrawn_passages(
        _PENDING_GET_GUIDANCE,
        PENDING_GET_TAUGHT_PASSAGES,
        withdrawn_modules=withdrawn_modules,
    )


def result_state_for_operation_outcome(
    outcome: OperationOutcome | None,
) -> ResultState:
    """Project one durable Operation ending onto its result capability."""

    if outcome is None:
        return ResultState.PENDING
    return _RESULT_STATE_BY_OUTCOME[outcome]


class AsyncResultMixin(ResultCapability):
    def __await__(self) -> Generator[object, None, object]:
        if get_sandbox_ctx().execution_mode != "code":
            raise TypeError("Direct Handle waiting requires a managed Code runtime")
        if not isinstance(self, BaseHandle):
            raise TypeError("Async result waiting requires a Handle")
        # Use the declared method so authorization, the tool receipt, and the
        # Handle's result projection stay identical to an explicit get call.
        return self._wait_for_result(self).__await__()

    async def _wait_for_result(self, handle: BaseHandle) -> object:
        token = _AWAITED_HANDLE.set(handle)
        try:
            return await self.get()
        finally:
            _AWAITED_HANDLE.reset(token)

    class get(HandleTool):
        async def __call__(self) -> object:
            handle = self._handle
            operation_id = getattr(handle, "operation_id", None)
            if not isinstance(operation_id, str) or not operation_id:
                raise HandleNotReady(
                    "Handle has no operation_id; get() cannot read a result; "
                    f"handle_type={type(handle).__qualname__!r}"
                )
            value = await read_async_result(handle, operation_id=operation_id)
            if isinstance(handle, ResultCapability):
                return type(handle).result_outcome(value)
            return value


async def read_async_result(handle: BaseHandle, *, operation_id: str) -> object:
    """Read a job Handle's committed terminal result in its execution context.

    Agent Step passes a five-second settle window so the owner event-waits on
    the canonical Operation subscription and then returns the current record.
    In managed Code, get() reads the current record immediately. Direct
    awaiting waits for a terminal result within the operation's hard timeout.
    Both read its committed value or raise its typed failure. A pending
    operation or an unreadable Handle raises ``HandleNotReady``.
    """
    ctx = get_sandbox_ctx()
    if ctx.execution_mode == "agent_step":
        settle_seconds: float | None = AGENT_STEP_SETTLE_SECONDS
    elif _AWAITED_HANDLE.get() is handle:
        settle_seconds = None
    else:
        settle_seconds = 0
    request: dict[str, object] = {
        "operation_id": operation_id,
        "settle_seconds": settle_seconds,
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
            raise HandleNotReady(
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
        snapshot = ctx.tool_docs_snapshot
        message = (
            "This Handle is not ready. Await the Handle to wait for its result."
            if ctx.execution_mode == "code"
            else pending_handle_message(
                operation_id,
                withdrawn_modules=frozenset(
                    () if snapshot is None else snapshot.withdrawn_modules
                ),
            )
        )
        raise HandleNotReady(
            message,
            handle=PendingHandleReference(
                handle_type=type(handle).__name__,
                operation_id=OperationId(operation_id),
            ),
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
    "AGENT_STEP_SETTLE_SECONDS",
    "PENDING_GET_TAUGHT_PASSAGES",
    "AsyncResultMixin",
    "HandleNotReady",
    "InteractionDeliveryFailed",
    "InteractionHandleError",
    "PendingHandleReference",
    "pending_handle_message",
    "read_async_result",
    "result_state_for_operation_outcome",
]

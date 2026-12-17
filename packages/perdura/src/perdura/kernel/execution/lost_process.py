"""What a Step whose process was replaced states to its Agent.

The process that ran the Step is gone, so the names the Step bound are gone
with it. The namespace those names came from is stated once, by the namespace
recovery section. This statement keeps the sessions closed because the
restored namespace does not reference them, and the operations the lost Step
started. Those operations are not touched: each keeps running and delivers
its result as a ``handle.ready`` item, as any operation whose Handle has no
name does.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.agent_failure import CallOutcome, call_label
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.agent_context import (
    AgentInterruptedCall,
    AgentInterruptedCallOutcome,
)
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.kernel.execution.sandbox_errors import is_dead_residency_error
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.operation.handle_ready import handle_type_for_identity_kind

if TYPE_CHECKING:
    from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import StepId
from pydantic import BaseModel, ConfigDict


class LostStepOperation(BaseModel):
    """One Handle Operation a lost Step started."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str
    handle_type: str
    call: str | None
    outcome: OperationOutcome | None


class LostProcessFacts(BaseModel):
    """Everything the Host knows about a Step whose process was replaced."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    restored_step_index: int | None
    closed_resources: tuple[HeldResource, ...] = ()
    operations: tuple[LostStepOperation, ...] = ()


def restored_step_index(state: ContextState) -> int | None:
    """The conversation index of the Context's committed namespace head."""

    head = state.namespace_head
    return (
        None
        if head is None or head.step_id is None
        else int(state.step(head.step_id).seq)
    )


def unsaved_interrupted_step(state: ContextState) -> bool:
    """Whether the newest terminal Step lost its namespace with its process.

    A process replacement is a runtime interruption or a dead residency. The
    namespace head is the only saved generation. When that head is missing, or
    belongs to an earlier Step, the replaced Step's memory changes were not
    retained. A Step that published the head kept its names. An ordinary
    exception is not a process replacement.
    """

    latest = next(
        (step for step in reversed(state.steps) if step.terminal is not None),
        None,
    )
    if latest is None or latest.terminal is None:
        return False
    terminal = latest.terminal
    replaced = terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED or (
        terminal.error is not None and is_dead_residency_error(terminal.error)
    )
    if not replaced:
        return False
    head = state.namespace_head
    return head is None or head.step_id != latest.step_id


def interrupted_step_calls(state: ContextState) -> tuple[AgentInterruptedCall, ...]:
    """The calls the newest terminal Step issued, in issue order, one per call.

    Each is the label its outcome-unknown sentence uses, with the outcome the
    Host recorded. The decision and a tool's boundary report are not calls of
    their own. The recorded arguments are the masked ones.
    """

    latest = next(
        (step for step in reversed(state.steps) if step.terminal is not None), None
    )
    if latest is None:
        return ()
    decision = state.operations.decision_of(latest.step_id)
    calls: list[AgentInterruptedCall] = []
    for record in state.operations.originated_by_step(latest.step_id):
        request = record.request
        if (
            request.tool_name is None
            or request.name == TOOL_OUTCOME_SYSCALL
            or (decision is not None and record.operation_id == decision.operation_id)
        ):
            continue
        label = call_label(request.tool_name, request.arguments)
        if label is None:
            continue
        calls.append(
            AgentInterruptedCall(call=label, outcome=_interrupted_outcome(record))
        )
    return tuple(calls)


def _interrupted_outcome(record: OperationRecord) -> AgentInterruptedCallOutcome:
    if record.outcome is OperationOutcome.SUCCEEDED:
        return AgentInterruptedCallOutcome.SUCCEEDED
    if record.outcome is OperationOutcome.OUTCOME_UNKNOWN:
        return AgentInterruptedCallOutcome.OUTCOME_UNKNOWN
    if record.outcome is OperationOutcome.CANCELLED or (
        record.outcome is None and record.phase is OperationPhase.REQUEST_COMMITTED
    ):
        return AgentInterruptedCallOutcome.NOT_STARTED
    if record.outcome is None:
        return AgentInterruptedCallOutcome.OUTCOME_UNKNOWN
    return AgentInterruptedCallOutcome.FAILED


def lost_step_operations(
    operations: OperationState, step_id: StepId
) -> tuple[LostStepOperation, ...]:
    """The Handle Operations one Step started, in the order it started them."""

    found: list[LostStepOperation] = []
    for record in operations.originated_by_step(step_id):
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            continue
        identity = arguments.get("identity")
        if not isinstance(identity, dict):
            continue
        kind = identity.get("kind")
        handle_type = (
            handle_type_for_identity_kind(kind) if isinstance(kind, str) else None
        )
        if handle_type is None:
            continue
        found.append(
            LostStepOperation(
                operation_id=str(record.operation_id),
                handle_type=handle_type,
                call=record.request.tool_name,
                outcome=record.outcome,
            )
        )
    return tuple(found)


def _outcome_words(outcome: OperationOutcome | None) -> str:
    """A Handle Operation's recorded ending in the words call sentences use."""

    if outcome is None:
        return "still running"
    match outcome:
        case OperationOutcome.SUCCEEDED:
            return "succeeded"
        case OperationOutcome.OUTCOME_UNKNOWN:
            return CallOutcome.OUTCOME_UNKNOWN.value
        case OperationOutcome.CANCELLED:
            return CallOutcome.CANCELLED.value
        case OperationOutcome.FAILED | OperationOutcome.TIMED_OUT:
            return CallOutcome.FAILED.value


def lost_process_statement(facts: LostProcessFacts) -> str:
    """Sessions and operations a replaced process left; empty when it left none.

    Namespace facts belong to the recovery section, so this paragraph does not
    restate them.
    """

    sentences: list[str] = []
    if facts.closed_resources:
        closed = "; ".join(resource.handle_type for resource in facts.closed_resources)
        sentences.append(f"Sessions no name references any more were closed: {closed}.")
    if facts.operations:
        started = "; ".join(
            f"{operation.handle_type}"
            + (f" from {operation.call}" if operation.call else "")
            + f" ({_outcome_words(operation.outcome)})"
            for operation in facts.operations
        )
        sentences.append(
            "Operations this Step started were not stopped, and each result "
            f"arrives as a handle.ready item: {started}."
        )
    return " ".join(sentences)


__all__ = [
    "LostProcessFacts",
    "LostStepOperation",
    "interrupted_step_calls",
    "lost_process_statement",
    "lost_step_operations",
    "restored_step_index",
    "unsaved_interrupted_step",
]

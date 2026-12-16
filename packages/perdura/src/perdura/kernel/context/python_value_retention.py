"""Reference-led retention authority for Context-owned Python value graphs."""

from __future__ import annotations

from perdura.abi.execution.context_operations import (
    CONTEXT_CREATION_OPERATIONS,
    ContextCreateAdmission,
)
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.syscall import OperationOutcome, SyscallRequest
from perdura.abi.plugin.events import CodeActionSpec
from perdura.abi.tool.handle_ready import CodeHandleIdentity, ContextGoalIdentity
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.long_text import collect_long_text_refs
from perdura.kernel.operation.handle_terminal_command import handle_public_identity


def invocation_request_value_refs(
    request: SyscallRequest,
) -> tuple[PythonValueRef, ...]:
    """Retain admitted transfers even before the target invocation can commit."""
    if request.name not in CONTEXT_CREATION_OPERATIONS:
        return ()
    invocation = ContextCreateAdmission.model_validate(request.arguments)
    return tuple(
        reference
        for reference in (
            invocation.arguments_ref,
            invocation.return_contract_ref,
        )
        if reference is not None
    )


def code_run_result_refs(state: ContextState) -> frozenset[PythonValueRef]:
    return frozenset(
        item.result
        for item in state.code_runs.settled
        if isinstance(item.result, PythonValueRef)
    )


def retained_python_value_refs(
    state: ContextState,
) -> frozenset[PythonValueRef]:
    """Collect typed refs reachable from one recovered canonical Context state."""

    retained: set[PythonValueRef] = set(code_run_result_refs(state))
    signature = state.record.goal_signature
    if signature.arguments is not None:
        retained.add(signature.arguments)
    if signature.return_contract is not None:
        retained.add(signature.return_contract)
    outcome = state.record.goal_outcome
    if isinstance(outcome, ContextGoalReturned) and isinstance(
        outcome.value, PythonValueRef
    ):
        retained.add(outcome.value)
    for step in state.steps:
        execution = step.execution
        if (
            execution is not None
            and execution.execution_result is not None
            and isinstance(execution.execution_result.value, PythonValueRef)
        ):
            retained.add(execution.execution_result.value)
        if execution is not None and execution.text_output.body_ref is not None:
            retained.add(execution.text_output.body_ref)
        if execution is not None:
            for call in execution.tool_calls:
                retained.update(collect_long_text_refs(call.args))
                retained.update(collect_long_text_refs(call.result))
        terminal = step.terminal
        if (
            terminal is not None
            and terminal.output is not None
            and isinstance(terminal.output.value, PythonValueRef)
        ):
            retained.add(terminal.output.value)
    for record in state.events.subscriptions:
        action = record.subscription.action
        if not isinstance(action, CodeActionSpec):
            continue
        retained.add(action.arguments_ref)
    for operation in state.operations.operations:
        retained.update(invocation_request_value_refs(operation.request))
        retained.update(collect_long_text_refs(operation.request.arguments))
        if operation.result is not None:
            retained.update(collect_long_text_refs(operation.result.value))
        if operation.outcome is not OperationOutcome.SUCCEEDED:
            continue
        # A created Context settles its creator operation with its returned
        # value, which the creator reads back through `operation.result.read`.
        identity = handle_public_identity(operation)
        if operation.request.name not in CONTEXT_CREATION_OPERATIONS and not isinstance(
            identity, CodeHandleIdentity | ContextGoalIdentity
        ):
            continue
        raw_result = operation.succeeded_result.value
        if isinstance(raw_result, dict) and frozenset(raw_result) == frozenset(
            {"python_value_id"}
        ):
            retained.add(PythonValueRef.model_validate(raw_result))
    for frame in state.inbox.frames:
        retained.update(collect_long_text_refs(frame.payload))
    for record in state.step_prompts.records:
        retained.update(collect_long_text_refs(record.visible_messages))
    return frozenset(retained)


__all__ = ["retained_python_value_refs"]

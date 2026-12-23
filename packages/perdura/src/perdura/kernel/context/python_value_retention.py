"""Reference-led retention authority for Context-owned Python value graphs."""

from __future__ import annotations

from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.long_text import collect_long_text_refs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.operation.handle_terminal_command import handle_public_identity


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
    for step in legacy_steps.retained_steps(state):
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
    for operation in state.operations.operations:
        retained.update(collect_long_text_refs(operation.request.arguments))
        if operation.result is not None:
            retained.update(collect_long_text_refs(operation.result.value))
        if operation.outcome is not OperationOutcome.SUCCEEDED:
            continue
        # A code Handle settles with its value, which its owner reads back
        # through `operation.result.read`.
        if not isinstance(handle_public_identity(operation), CodeHandleIdentity):
            continue
        raw_result = operation.succeeded_result.value
        if isinstance(raw_result, dict) and frozenset(raw_result) == frozenset(
            {"python_value_id"}
        ):
            retained.add(PythonValueRef.model_validate(raw_result))
    for frame in state.inbox.frames:
        retained.update(collect_long_text_refs(frame.payload))
    for record in legacy_steps.step_prompts(state).records:
        retained.update(collect_long_text_refs(record.visible_messages))
    return frozenset(retained)


__all__ = ["retained_python_value_refs"]

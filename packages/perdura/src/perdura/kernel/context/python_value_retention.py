"""Which Context values cleanup may delete.

Only a Python value is ever deleted, and only when no retained reader names
it: a settled CodeRun's result, a code Handle's settled value, or a retired
Step's result. Long text and result bodies are history and stay while the
Context exists, so a Message whose frame or Operation is gone still reads
its long text. Bytes another kept entry or a Resource shares stay too.
"""

from __future__ import annotations

from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.resource import ResourceDigest
from perdura.abi.tool.handle_ready import CodeHandleIdentity
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.operation.handle_terminal_command import handle_public_identity

_REF_SHAPES = frozenset(
    (frozenset({"python_value_id"}), frozenset({"python_value_id", "digest"}))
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
    """The Python values a reader of one complete Context state can still ask for."""

    retained: set[PythonValueRef] = set(code_run_result_refs(state))
    for step in legacy_steps.retained_steps(state):
        execution = step.execution
        if (
            execution is not None
            and execution.execution_result is not None
            and isinstance(execution.execution_result.value, PythonValueRef)
        ):
            retained.add(execution.execution_result.value)
        terminal = step.terminal
        if (
            terminal is not None
            and terminal.output is not None
            and isinstance(terminal.output.value, PythonValueRef)
        ):
            retained.add(terminal.output.value)
    for operation in state.operations.operations:
        if operation.outcome is not OperationOutcome.SUCCEEDED:
            continue
        # A code Handle settles with its value, which its owner reads back
        # through `operation.result.read`.
        if not isinstance(handle_public_identity(operation), CodeHandleIdentity):
            continue
        raw_result = operation.succeeded_result.value
        if isinstance(raw_result, dict) and frozenset(raw_result) in _REF_SHAPES:
            retained.add(PythonValueRef.model_validate(raw_result))
    return frozenset(retained)


def discardable_value_digests(
    state: ContextState, retained: frozenset[PythonValueRef]
) -> frozenset[ResourceDigest]:
    """The bytes of indexed Python values that nothing retained names."""

    retained_ids = frozenset(reference.python_value_id for reference in retained)
    candidates: set[ResourceDigest] = set()
    kept: set[ResourceDigest] = {record.digest for record in state.resources.records}
    for entry in state.value_index.entries:
        if (
            isinstance(entry, StoredValue)
            and entry.kind is ValueKind.PYTHON_VALUE
            and entry.python_value_id not in retained_ids
        ):
            candidates.add(entry.digest)
        else:
            kept.add(entry.digest)
    return frozenset(candidates - kept)


def text_value_refs(state: ContextState) -> tuple[PythonValueRef, ...]:
    """Every long text body the Context indexed, in commit order."""

    return tuple(entry.ref for entry in state.value_index.stored(ValueKind.LONG_TEXT))


__all__ = [
    "code_run_result_refs",
    "discardable_value_digests",
    "retained_python_value_refs",
    "text_value_refs",
]

"""The one bound on a Run that repeats Steps without progress.

A NORMAL Step made progress when it consumed new input, changed state, or
observed something its window has not. A Step that ended in a failure is
judged by what it did, never by the values it left: its state changed only
through an external effect (a changed file or a settled mutating Operation),
and its observation is its attempt (code, failure kind and place, requests),
so a namespace value, printed text or exception message that differs on every
attempt does not make the same failure progress. The
verdict is decided once, at the Step's exit admission, from the admitted
command and the Run's Step records, and recorded on the Step's terminal, so a
later admission reads earlier verdicts instead of re-deriving them from records
that no longer hold the exit command's facts.
"""

from __future__ import annotations

import json
from collections.abc import Container

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN
from perdura.abi.tool.effect import ToolEffect
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.captured_write_messages import captured_file_changes
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepProgress,
    StepTerminalKind,
    text_sha256,
)
from perdura.kernel.execution.namespace_observation import StepNamespaceObservation
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_observation import (
    code_observation_digest,
    step_observation_digest,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.execution.step_write_receipt_assembly import step_changes_files
from perdura.kernel.run.commands import RecordStepExit, RunContinue, RunFail
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import StepSeq

# What a Step exit mints for its own Run, and a Step's own shows: the call's
# output, which the next Step reads but which is never new input to it.
_CALL_OUTPUT_NAMES = frozenset(
    {
        STEP_REPORT,
        STEP_WRITE_RECEIPT,
        STEP_CHECK_RECEIPT,
        FILE_SHOWN,
        OBSERVATION_SHOWN,
    }
)

_EMPTY_NAMESPACE: tuple[object, ...] = ((), (), ())

# The terminal kinds of a Step whose code or decision ended in a failure. An
# ERROR also ends its Run on its own transition, so the limit never converts
# it; its verdict is still the failed-Step verdict.
_FAILURE_KINDS = frozenset({StepTerminalKind.FAILED, StepTerminalKind.ERROR})


def admit_progress(
    command: RecordStepExit,
    state: ContextState,
    *,
    max_steps_without_progress: int,
) -> tuple[RecordStepExit, StepSeq | None]:
    """Record this Step's progress verdict, and end a Run that has none.

    Returns the command with `terminal.progress` set and, when the streak
    reached the limit on a continuing Step, a `RunFail` transition. The second
    value is the index of the first Step of the streak when this Step is one
    short of the limit, for the Step's report; otherwise None.
    """

    if max_steps_without_progress < 1:
        raise ValueError("The no-progress limit requires a positive count")
    step = state.step(command.step_id)
    if (
        step.mode is not StepMode.NORMAL
        or command.terminal.kind is StepTerminalKind.CANCELLED
    ):
        return command, None
    history = state.step_progress_history().of_attempt(command.run_id, command.attempt)
    operations = state.operations.originated_by_step(command.step_id)
    new_input = _consumed_new_input(state, step)
    failed = command.terminal.kind in _FAILURE_KINDS
    state_changed = (
        step_changes_files(command)
        or any(
            operation.outcome is OperationOutcome.SUCCEEDED
            and operation.request.tool_effect is ToolEffect.MUTATE
            for operation in operations
        )
        or (not failed and _namespace_changed(command, history.namespace))
    )
    execution = command.execution
    digest = step_observation_digest(
        command.terminal,
        printed_sha256=(
            execution.text_output.whole_text_sha256()
            if execution is not None
            else text_sha256(command.unexecuted_output)
        ),
        operations=operations,
        # A decision failure ran no code; the text it returned in place of
        # code (an output limit's cut code) is that Step's attempt.
        code=(
            execution.canonical_code
            if execution is not None
            else (command.unexecuted_output or None)
        ),
    )
    progress = _classify_progress(
        new_input=new_input,
        state_changed=state_changed,
        observation_digest=digest,
        seen=history.observations,
        previous=history.latest,
    )
    streak = progress.streak
    terminal = command.terminal.model_copy(update={"progress": progress})
    admitted = command.model_copy(update={"terminal": terminal})
    if streak == 0:
        return admitted, None
    first = step if streak == 1 else state.step(history.steps[1 - streak])
    if (
        streak >= max_steps_without_progress
        and isinstance(command.transition, RunContinue)
        and terminal.kind is not StepTerminalKind.ERROR
    ):
        error = terminal.error
        summary = (
            f"No progress in Steps {int(first.seq)}..{int(step.seq)}: "
            "no new input, no state change and no new observation"
        )
        return (
            admitted.model_copy(
                update={
                    "transition": RunFail(
                        error=RunFailure(
                            category=(
                                ErrorCategory.EXECUTION_FAILED
                                if error is None
                                else error.category
                            ),
                            developer=DeveloperDiagnostic(summary=summary),
                            agent_sentence=stated_text_sentence(
                                None,
                                summary,
                                FailureClause.DID_NOT_COMPLETE,
                                subject="This Agent",
                            ),
                            exit_code=1,
                            limit=RunLimit.NO_PROGRESS,
                        ),
                        origin=RunFailureClaimOrigin.SYSTEM_LIMIT,
                    )
                }
            ),
            None,
        )
    if streak == max_steps_without_progress - 1:
        return admitted, first.seq
    return admitted, None


def step_progress(
    *,
    new_input: bool,
    state_changed: bool,
    observation_digest: str,
    earlier: tuple[StepProgress | None, ...],
) -> StepProgress:
    """One Step's verdict from its own facts and its earlier Steps' verdicts.

    `earlier` is newest first. The window is every earlier Step back to, and
    including, the latest one that brought new input or changed state; a Step
    with no recorded verdict bounds it.
    """

    window: list[str] = []
    for recorded in earlier:
        if recorded is None:
            break
        window.append(recorded.observation_digest)
        if recorded.new_input or recorded.state_changed:
            break
    return _classify_progress(
        new_input=new_input,
        state_changed=state_changed,
        observation_digest=observation_digest,
        seen=window,
        previous=earlier[0] if earlier else None,
    )


def _classify_progress(
    *,
    new_input: bool,
    state_changed: bool,
    observation_digest: str,
    seen: Container[str],
    previous: StepProgress | None,
) -> StepProgress:
    made_progress = new_input or state_changed or observation_digest not in seen
    return StepProgress(
        observation_digest=observation_digest,
        new_input=new_input,
        state_changed=state_changed,
        streak=0 if made_progress else (1 if previous is None else previous.streak + 1),
    )


def _consumed_new_input(state: ContextState, step: StepProjection) -> bool:
    """Whether the Step consumed a delivery that is not an earlier call's output.

    A wake is such a delivery. `wake_message_ids` alone is not evidence:
    admission lists every wake-eligible inbox message there, a failed Step's
    own report included. A delivery whose frame this state no longer holds
    cannot be shown to be a call output, so it counts as input.
    """

    return any(
        not state.inbox.has_frame(message_id)
        or state.inbox.frame(message_id).meta.name not in _CALL_OUTPUT_NAMES
        for message_id in step.inbox_message_ids
    )


def _namespace_changed(
    command: RecordStepExit, previous: StepNamespaceObservation | None
) -> bool:
    execution = command.execution
    current = None if execution is None else execution.namespace_observation
    if current is None:
        return False
    return _namespace_view(current) != (
        _EMPTY_NAMESPACE if previous is None else _namespace_view(previous)
    )


def _namespace_view(observation: StepNamespaceObservation) -> tuple[object, ...]:
    """The namespace by value: assignment stamps and reads are not changes."""

    return (
        tuple(
            (
                function.public_path,
                function.signature,
                function.documentation_summary,
                function.is_coroutine,
            )
            for function in observation.functions
        ),
        tuple(handle.model_dump_json() for handle in observation.handles),
        tuple(
            (
                variable.public_path,
                variable.value_type,
                variable.bounded_value_excerpt,
                variable.estimated_bytes,
            )
            for variable in observation.variables
        ),
    )


def code_run_observation_digest(
    *,
    code: str,
    outcome: str,
    failed: bool,
    exception_type: str | None,
    failed_line: int | None,
    printed: str,
    value_excerpt: str | None,
    inputs_digest: str,
    operations: tuple[OperationRecord, ...],
) -> str:
    """Digest what one CodeRun observed, judged like a Step's observation.

    A failed CodeRun is its attempt: the code, the kind and place of the
    failure and the requests it issued, never the failure's message or what it
    printed. A completed CodeRun also observed its output and its value.
    """

    requests = [
        {"name": str(operation.request.name), "arguments": operation.request.arguments}
        for operation in operations
    ]
    observation: dict[str, object] = {
        "outcome": outcome,
        "code": code_observation_digest(code),
        "inputs": inputs_digest,
        "requests": requests,
    }
    if failed:
        observation["failure"] = [exception_type, failed_line]
    else:
        observation["printed"] = text_sha256(printed)
        observation["value"] = value_excerpt
    return text_sha256(json.dumps(observation, sort_keys=True, default=str))


def code_run_state_changed(
    *, succeeded: bool, namespace_written: bool, operations: tuple[OperationRecord, ...]
) -> bool:
    """A successful write Operation, or names assigned by a completed CodeRun."""

    return (
        (succeeded and namespace_written)
        or captured_file_changes(operations)
        or any(
            operation.outcome is OperationOutcome.SUCCEEDED
            and operation.request.tool_effect is ToolEffect.MUTATE
            for operation in operations
        )
    )


__all__ = [
    "admit_progress",
    "code_run_observation_digest",
    "code_run_state_changed",
    "step_progress",
]

"""Admit a completed Compression Step's result, or record its Step as failed.

The canonical Step-exit decision rejects a special Step's non-conforming exit
as a located failed Step followed by continuation; a Compression result that
does not shorten its target is one such exit. Deciding it here, before the
`step.exit_recorded` fact is built, keeps the fact and the state it reduces to
in agreement and never refuses the Step exit.
"""

from __future__ import annotations

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import CompactionSourceChanged
from perdura.kernel.execution.code_history_compaction import CompactionTarget
from perdura.kernel.execution.code_history_state import (
    CompactionNotShorter,
    compacted_code_history,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.execution.step_sentences import StepSentence, step_sentence
from perdura.kernel.run.commands import RecordStepExit, RunContinue

COMPRESSION_RESULT_ADMISSION_LOCATION = "run.record_step_exit"
_NOT_SHORTER_SUMMARY = "Compression did not shorten its target"
_NO_TEXT_SUMMARY = "Compression returned no compacted text"
_TARGET_NAMES = {
    CompactionTarget.CODE_HISTORY: "the Code History",
    CompactionTarget.RETAINED_TURNS: "the retained transcript",
}


def admit_compression_result(
    command: RecordStepExit, context: ContextState
) -> RecordStepExit:
    """The exit as recorded: unchanged, or a FAILED Compression Step."""

    step = context.step(command.step_id)
    execution = command.execution
    plan = step.code_history_compaction
    if (
        step.mode is not StepMode.COMPRESSION
        or command.terminal.kind is not StepTerminalKind.COMPLETED
        or plan is None
        or execution is None
    ):
        return command
    text = execution.code_history_compaction_result
    if text is None or not text.strip():
        error = StepError(
            category=ErrorCategory.INPUT_VALIDATION,
            developer=DeveloperDiagnostic(summary=_NO_TEXT_SUMMARY),
            agent_sentence=step_sentence(StepSentence.COMPRESSION_EMPTY),
            location=COMPRESSION_RESULT_ADMISSION_LOCATION,
        )
    else:
        try:
            outcome = compacted_code_history(
                context.conversation.code_history,
                plan=plan,
                compacted_text=text,
            )
        except CompactionSourceChanged as error_source:
            error = StepError(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary=str(error_source)),
                agent_sentence=step_sentence(StepSentence.COMPRESSION_SOURCE_CHANGED),
                location=COMPRESSION_RESULT_ADMISSION_LOCATION,
                expected=True,
            )
        else:
            if not isinstance(outcome, CompactionNotShorter):
                return command
            error = StepError(
                category=ErrorCategory.INPUT_VALIDATION,
                developer=DeveloperDiagnostic(summary=_NOT_SHORTER_SUMMARY),
                agent_sentence=step_sentence(
                    StepSentence.COMPRESSION_NOT_SHORTER,
                    target=_TARGET_NAMES[outcome.target],
                    before=outcome.before_characters,
                    after=outcome.after_characters,
                ),
                location=COMPRESSION_RESULT_ADMISSION_LOCATION,
            )
    return command.model_copy(
        update={
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=error,
                execution_result=execution.execution_result,
                failure_origin=StepFailureOrigin.LIVE,
                namespace_manifest_sha256=command.terminal.namespace_manifest_sha256,
            ),
            "transition": RunContinue(),
        }
    )


__all__ = [
    "COMPRESSION_RESULT_ADMISSION_LOCATION",
    "admit_compression_result",
]

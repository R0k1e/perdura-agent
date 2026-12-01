"""Pure assembly of execution outcomes into canonical Step terminal values."""

from perdura.kernel.execution.models import (
    StepCancelledExit,
    StepCompletedExit,
    StepExecutionRecord,
    StepExit,
    StepFailedExit,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.step_interruption import StepExecutionEvidence


def step_terminal_from_exit(
    exit: StepExit,
    execution: StepExecutionRecord | None,
    namespace_manifest_sha256: NamespaceManifestChecksum | None,
) -> StepTerminal:
    """Preserve the executor's result, interruption and generation evidence."""
    if namespace_manifest_sha256 is not None and execution is None:
        raise ValueError("A published namespace requires recorded execution")
    if isinstance(exit, StepCancelledExit):
        return StepTerminal(
            kind=StepTerminalKind.CANCELLED,
            output=None,
            error=None,
            cancellation_reason=exit.reason,
            cancellation_mode=exit.mode,
            cancellation_mode_origin=exit.mode_origin,
            execution=StepExecutionEvidence(
                code_began=False, outcome_unknown_operation_ids=()
            ),
        )
    if isinstance(exit, StepCompletedExit):
        return StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=exit.output,
            error=None,
            namespace_manifest_sha256=namespace_manifest_sha256,
        )
    return StepTerminal(
        kind=StepTerminalKind.FAILED
        if isinstance(exit, StepFailedExit)
        else StepTerminalKind.ERROR,
        output=None,
        error=exit.error,
        execution_result=None if execution is None else execution.execution_result,
        failure_origin=exit.origin if isinstance(exit, StepFailedExit) else None,
        interruption=exit.interruption if isinstance(exit, StepFailedExit) else None,
        namespace_manifest_sha256=namespace_manifest_sha256,
    )

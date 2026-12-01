"""Assemble one runtime report into the owning Context's canonical command."""

from perdura.abi.notice.message import MessageSource
from perdura.kernel.execution.directives import (
    StepExecutionReport,
)
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import RecordStepExit
from perdura.kernel.run.decisions import step_terminal_from_exit
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import OccurredAt


def run_step_exit_command(
    step: StepProjection,
    report: StepExecutionReport,
    *,
    occurred_at: OccurredAt,
    source: MessageSource,
) -> Command:
    """Keep all execution evidence; the canonical decider chooses the transition."""
    return Command(
        command_id=derive_step_exit_command_id(step.started_message_id),
        name=RECORD_STEP_EXIT,
        data=RecordStepExit(
            context_id=step.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            attempt=step.attempt,
            message_id=derive_step_terminal_message_id(step.started_message_id),
            occurred_at=occurred_at,
            source=source,
            terminal=step_terminal_from_exit(
                report.exit, report.execution, report.namespace_manifest_sha256
            ),
            execution=report.execution,
            transition=report.transition,
            namespace_handle_types=report.namespace_handle_types,
            captured_file_writes=report.captured_file_writes,
            captured_file_reads=report.captured_file_reads,
            workdir_delta=report.workdir_delta,
            unexecuted_output=report.unexecuted_output,
        ),
    )

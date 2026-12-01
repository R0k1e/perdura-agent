"""Native Run and Step facts for the Context Message log."""

from __future__ import annotations

from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.change import ContextChanged
from perdura.kernel.context.work.models import WorkWaitResolved
from perdura.kernel.execution.captured_file_operations import CapturedFileOperations
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepTerminal,
)
from perdura.kernel.execution.step_report_body import StepReportBody
from perdura.kernel.execution.step_write_receipt import StepWriteReceiptBody
from perdura.kernel.run.commands import RunTransition
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, MessageId, RunId, StepId
from pydantic import BaseModel, ConfigDict, Field

RUN_FAILED = parse_message_name("run.failed")
RUN_STARTED = parse_message_name("run.started")
RUN_CANCEL_REQUESTED = parse_message_name("run.cancel_requested")
RUN_PAUSE_REQUESTED = parse_message_name("run.pause_requested")
STEP_STARTED = parse_message_name("step.started")
STEP_EXIT_RECORDED = parse_message_name("step.exit_recorded")


class RunStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: RunId


class RunChanged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    run: RunRecord


class WaitResolutionAtAdmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    caused_by: MessageId | None
    data: WorkWaitResolved
    context_change: ContextChanged | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class StepStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    step: StepProjection
    wait_resolutions: tuple[WaitResolutionAtAdmission, ...] = ()


class StepExitFacts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    attempt: AttemptOrdinal
    terminal: StepTerminal
    transition: RunTransition
    phase: RunPhase
    captured_files: CapturedFileOperations | None = Field(
        default=None, exclude_if=lambda captures: captures is None
    )
    first_reachable: tuple[str, ...] = ()
    report: StepReportBody | None = Field(
        default=None, exclude_if=lambda report: report is None
    )
    write_receipt: StepWriteReceiptBody | None = Field(
        default=None, exclude_if=lambda receipt: receipt is None
    )
    idle: RunIdleReason | None = None


class StepExitRecorded(StepExitFacts):
    execution: StepExecutionRecord | None


RUN_IDLE = parse_message_name("run.idle")


class RunIdle(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    reason: RunIdleReason

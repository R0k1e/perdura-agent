"""Commands submitted to the owning Context for Run execution."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.execution.file_read_capture import CapturedFileRead
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.reference_input import (
    StepReferenceInput,
)
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.code_history_compaction import CodeHistoryCompactionPlan
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
    HandleTypeNames,
    StepError,
    StepExecutionRecord,
    StepTerminal,
)
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.step_interruption import (
    StepExecutionEvidence,
    StepInterruptionEvidence,
)
from perdura.kernel.run.failure import (
    RunFailure,
    RunFailureClaimOrigin,
    require_limit_origin,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


@unique
class RunTransitionKind(StrEnum):
    CONTINUE = "continue"
    RETURN = "return"
    FAIL = "fail"
    WAIT = "wait"


class RunContinue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.CONTINUE] = RunTransitionKind.CONTINUE


class RunReturn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.RETURN] = RunTransitionKind.RETURN
    value: PythonValueRef | HandleResultRef


class RunFail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.FAIL] = RunTransitionKind.FAIL
    error: RunFailure
    origin: RunFailureClaimOrigin

    @model_validator(mode="after")
    def _a_limit_is_a_limit_ending(self) -> RunFail:
        require_limit_origin(self.error, self.origin)
        return self


class RunWait(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.WAIT] = RunTransitionKind.WAIT
    message_ids: tuple[MessageId, ...]
    reason: RunWaitReason | None = None


RunTransition = Annotated[
    RunContinue | RunReturn | RunFail | RunWait, Field(discriminator="kind")
]


class RunCommand(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    run_id: RunId
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class StartRun(RunCommand):
    opening_facts: RunOpeningFacts | None = None
    opening_brief_message_ids: tuple[MessageId, ...] | None = None


class StartStep(RunCommand):
    step_id: StepId
    seq: StepSeq
    attempt: AttemptOrdinal
    inbox_message_ids: tuple[MessageId, ...]
    wake_message_ids: tuple[MessageId, ...] = ()
    mode: StepMode = StepMode.NORMAL
    retained_turn_window: RetainedTurnWindow | None = None
    code_history_compaction: CodeHistoryCompactionPlan | None = None
    reference_inputs: tuple[StepReferenceInput, ...] = ()


class RecordStepExit(RunCommand):
    step_id: StepId
    attempt: AttemptOrdinal
    terminal: StepTerminal
    execution: StepExecutionRecord | None = None
    transition: RunTransition
    namespace_handle_types: HandleTypeNames = ()
    captured_file_writes: tuple[CapturedFileWrite, ...] = ()
    captured_file_reads: tuple[CapturedFileRead, ...] = ()
    workdir_delta: WorkdirSnapshotDelta = WorkdirSnapshotDelta()
    unexecuted_output: str = ""


class CancelRun(RunCommand):
    reason: CancellationReason = CancellationReason.USER_REQUESTED
    mode: CancellationMode = CancellationMode.GRACEFUL
    mode_origin: CancellationModeOrigin = CancellationModeOrigin.REQUESTED


class PauseRun(RunCommand):
    """Request a pause after any currently active Step settles."""


class FailRun(RunCommand):
    error: RunFailure
    origin: RunFailureClaimOrigin
    open_step_id: StepId | None = None
    execution_evidence: StepExecutionEvidence

    @model_validator(mode="after")
    def _a_limit_is_a_limit_ending(self) -> FailRun:
        require_limit_origin(self.error, self.origin)
        return self

    @field_validator("origin")
    @classmethod
    def _require_system_origin(
        cls, value: RunFailureClaimOrigin
    ) -> RunFailureClaimOrigin:
        if value is RunFailureClaimOrigin.AGENT_CLAIMED:
            raise ValueError(
                "An Agent failure claim must come from its recorded Step exit"
            )
        return value


class RecoverInterruptedStep(RunCommand):
    step_id: StepId
    attempt: AttemptOrdinal
    error: StepError
    interruption: StepInterruptionEvidence
    # The Host runs no Steps: no later Step of this Run can go on with the work.
    steps_ended: bool = False

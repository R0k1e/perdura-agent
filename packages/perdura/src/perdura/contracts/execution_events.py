"""Native Run lifecycle events from the canonical Context log."""

from enum import StrEnum
from typing import Self

from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import ContextId, MessageId, RunId, StepId, StepSeq
from pydantic import BaseModel, ConfigDict, Field, model_validator


class RunEventKind(StrEnum):
    KEEPALIVE = "keepalive"
    STEP_STARTED = "step_started"
    STEP_SETTLED = "step_settled"
    PHASE_CHANGED = "phase_changed"
    IDLE = "idle"


class RunStepTextOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    text: str
    total_characters: int = Field(ge=0)
    omitted_characters: int = Field(ge=0)


class RunExecutionEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: RunEventKind
    context_id: ContextId
    run_id: RunId
    source_message_id: MessageId | None = Field(
        default=None,
        description="Opaque identity of the recorded fact or its scoped observation.",
    )
    step_id: StepId | None = None
    step_seq: StepSeq | None = None
    inbox_message_ids: tuple[MessageId, ...] = ()
    phase: RunPhase | None = None
    reason: str | None = None
    idle_reason: RunIdleReason | None = None
    wait_reason: RunWaitReason | None = None
    step_text_output: RunStepTextOutput | None = None
    cursor: MessageLogCursor

    @model_validator(mode="after")
    def _validate_phase_metadata(self) -> Self:
        if self.kind is RunEventKind.IDLE:
            if self.step_id is None or self.idle_reason is None:
                raise ValueError(
                    "An idle event requires its producing Step and idle_reason"
                )
        elif self.idle_reason is not None:
            raise ValueError("idle_reason belongs only to an idle event")
        if self.kind is RunEventKind.PHASE_CHANGED:
            if self.phase is None:
                raise ValueError("A phase_changed event requires its recorded phase")
        elif self.phase is not None or self.reason is not None:
            raise ValueError("Only phase_changed events carry phase and reason")
        if self.phase is RunPhase.WAITING:
            if self.wait_reason is None:
                raise ValueError("A waiting event requires its machine wait_reason")
        elif self.wait_reason is not None:
            raise ValueError("wait_reason belongs only to a waiting phase")
        if self.step_text_output is not None and self.phase not in {
            RunPhase.WAITING,
            RunPhase.SUCCEEDED,
            RunPhase.FAILED,
            RunPhase.CANCELLED,
        }:
            raise ValueError("step_text_output belongs only to a turn-ending phase")
        return self

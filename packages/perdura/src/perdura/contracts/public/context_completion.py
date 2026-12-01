"""Context-wide work evidence beside its canonical function outcome."""

from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.plugin.interaction_protocol import InteractionIntent
from perdura.contracts.context_goal import ContextGoalError, ContextGoalResultView
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field


class ContextFileWrite(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    step_seq: StepSeq
    terminal_at: OccurredAt
    change: CapturedFileChange


class ContextChangedFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    writes: tuple[ContextFileWrite, ...] = Field(min_length=1)
    before_hash: str | None = None
    after_hash: str | None = None
    unified_diff: str | None = None


class ContextPendingInteraction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId
    intent: InteractionIntent
    title: str = Field(min_length=1)
    body: str = ""


class ContextCompletionReport(ContextGoalResultView):
    execution_status: ContextExecutionStatus
    execution_error: ContextGoalError | None = None
    own_step_count: int = Field(ge=0)
    step_count: int = Field(ge=0)
    duration_ms: float | None = Field(default=None, ge=0)
    active_duration_ms: float = Field(ge=0)
    interaction: ContextPendingInteraction | None = None
    summary: str | None = None
    changed_files: tuple[ContextChangedFile, ...] = ()
    retry_count: int = Field(ge=0)

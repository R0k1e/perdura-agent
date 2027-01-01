"""Public read of how a Context's own work stands, and why it stopped."""

from enum import StrEnum, unique

from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.plugin.events import EventSourceKind
from perdura.abi.plugin.interaction_protocol import InteractionIntent
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.primitive.identities import ChannelId, ContextId, MessageId
from pydantic import BaseModel, ConfigDict, Field


@unique
class ContextStop(StrEnum):
    """Why a Context does nothing more by itself."""

    COMPLETED = "completed"
    FAILED = "failed"
    CLOSED = "closed"
    CANCELLED = "cancelled"
    PAUSED = "paused"
    AWAITING_ANSWER = "awaiting_answer"


class ContextFailureView(BaseModel):
    """Why the latest Inference failed; the provider fields are its own refusal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: str
    message: str = Field(min_length=1)
    limit: str | None = None
    provider_category: str | None = None
    provider_code: str | None = None
    cause_type: str | None = None


class ContextOpenQuestion(BaseModel):
    """The oldest request to the person that nobody answered yet."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId
    intent: InteractionIntent
    title: str
    body: str = ""


class ContextRemainingTrigger(BaseModel):
    """A trigger the Agent left that can start the Context again."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EventSourceKind
    name: str | None = None


class ContextCompletionView(BaseModel):
    """``stop`` is absent while the Context runs or waits for its own work.

    ``remaining`` names the triggers that hold nothing up: they have no end, or
    wait for somebody else. When ``missing_delegates`` names an unavailable
    receiver, the totals cover only the work that could be read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    stop: ContextStop | None = None
    missing_delegates: tuple[ContextId, ...] = ()
    own_usage: UsageMetrics = Field(default_factory=UsageMetrics)
    usage: UsageMetrics = Field(default_factory=UsageMetrics)
    model_calls: int = Field(default=0, ge=0)
    own_code_run_count: int = Field(default=0, ge=0)
    code_run_count: int = Field(default=0, ge=0)
    duration_ms: float | None = Field(default=None, ge=0)
    active_duration_ms: float = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    changed_files: tuple[CapturedFileChange, ...] = ()
    summary: str | None = None
    error: ContextFailureView | None = None
    question: ContextOpenQuestion | None = None
    remaining: tuple[ContextRemainingTrigger, ...] = ()


__all__ = [
    "ContextCompletionView",
    "ContextFailureView",
    "ContextOpenQuestion",
    "ContextRemainingTrigger",
    "ContextStop",
]

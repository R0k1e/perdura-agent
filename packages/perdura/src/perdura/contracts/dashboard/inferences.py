"""Inferences as the Dashboard reads them.

An opaque execution address names a recorded Inference or retained historical execution.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import UnreadableRecord
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunRef,
    DashboardProviderMessageView,
    DashboardTurnUsageView,
)
from perdura.contracts.dashboard.inference_configuration import (
    DashboardInferenceConfigurationView,
)
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class DashboardInferencePhase(StrEnum):
    """Lifecycle shown for native Inferences and retained executions."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DashboardInferenceNameSource(StrEnum):
    AUTO = "auto"


class DashboardInferenceLimit(StrEnum):
    NO_PROGRESS = "no_progress"
    COMPUTE_CEILING = "compute_ceiling"
    STEP_COMPUTE_DEADLINE = "step_compute_deadline"
    CONTEXT_WINDOW = "context_window"


class DashboardInferenceFailureCause(StrEnum):
    """Why a failed execution stopped, for a person to read.

    Derived from the execution's recorded failure origin and category, never
    from its failure text.
    """

    AGENT_REPORTED = "agent_reported"
    LIMIT_REACHED = "limit_reached"
    MODEL_REQUEST_FAILED = "model_request_failed"
    ENVIRONMENT_FAILED = "environment_failed"
    RUNTIME_FAULT = "runtime_fault"
    # The execution could not start: its workspace's existing folder was gone.
    WORKSPACE_FOLDER_MISSING = "workspace_folder_missing"


class DashboardInferenceSummaryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress
    # Only a continuation after a full context names its first part.
    first_inference_id: InferenceAddress | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The display name: a recorded name, else the caller's, else the
    # trigger excerpt. `name_source` is set only for a recorded name.
    name: str
    name_source: DashboardInferenceNameSource | None = None
    # An excerpt of the Message a conversation Inference answers.
    trigger_excerpt: str | None = None
    # True when the Runtime admitted it to maintain the Agent's context.
    maintenance: bool | None = None
    phase: DashboardInferencePhase
    admitted_at: OccurredAt
    started_at: OccurredAt | None = None
    settled_at: OccurredAt | None = None
    wait_reason: str | None = None
    # The Agent's reported reason or a redacted, bounded diagnostic line.
    failure: str | None = None
    # None for an Inference that did not fail, or failed with no recorded origin.
    failure_cause: DashboardInferenceFailureCause | None = None
    # The declared limit a `limit_reached` Inference reached, as its failure records it.
    failure_limit: DashboardInferenceLimit | None = None
    # Set when a failed model request ended the Inference.
    model_failure: DashboardModelFailureView | None = None

    @model_validator(mode="after")
    def _a_limit_belongs_to_a_limit_cause(self) -> DashboardInferenceSummaryView:
        if (
            self.failure_limit is not None
            and self.failure_cause is not DashboardInferenceFailureCause.LIMIT_REACHED
        ):
            raise ValueError("Only an Inference that reached a limit names one")
        return self


class DashboardInferenceListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    items: tuple[DashboardInferenceSummaryView, ...]
    # The Inferences whose stored rows do not read; left out while there are none.
    unreadable: tuple[UnreadableRecord, ...] = Field(
        default=(), exclude_if=lambda records: not records
    )
    next_cursor: MessageLogCursor | None = None

    @model_validator(mode="after")
    def valid_owners(self) -> DashboardInferenceListView:
        if any(item.context_id != self.context_id for item in self.items):
            raise ValueError("Inference list contains a foreign Context")
        return self


class DashboardInferenceNamingUsageView(BaseModel):
    """What an Inference's one naming inference cost; never a turn's usage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    total_cost: float = 0.0


class DashboardInferenceDetailView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress
    cursor: MessageLogCursor
    observed_at: OccurredAt
    inference: DashboardInferenceSummaryView
    turn_count: int = Field(ge=0)
    code_run_count: int = Field(ge=0)
    # CodeRuns that failed or were interrupted.
    failed_code_run_count: int = Field(ge=0)
    active_code_run_count: int = Field(ge=0)
    configuration: DashboardInferenceConfigurationView
    naming_usage: DashboardInferenceNamingUsageView | None = None

    @model_validator(mode="after")
    def valid_evidence_owner(self) -> DashboardInferenceDetailView:
        if self.configuration.lineage[-1].context_id != self.context_id:
            raise ValueError("Inference configuration belongs to another Context")
        expected = (self.context_id, self.inference_id)
        if (self.inference.context_id, self.inference.inference_id) != expected:
            raise ValueError("Inference detail summary has a different owner")
        return self


class DashboardInferenceTurnView(BaseModel):
    """One model call of an Inference: its text, its cost and its CodeRun."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn: int = Field(ge=0)
    requested_at: OccurredAt | None
    completed_at: OccurredAt | None
    duration_ms: int | None = Field(default=None, ge=0)
    # The model's own words of this turn, absent when it wrote none.
    text: str | None
    finish_reason: str | None
    usage: DashboardTurnUsageView | None
    code_run: DashboardCodeRunRef | None


class DashboardInferenceRequestPurpose(StrEnum):
    REPLY = "reply"
    MAINTENANCE = "maintenance"
    # The request that proposed the Inference's display name.
    NAMING = "naming"


class DashboardInferenceRequestRef(BaseModel):
    """One request an Inference sent to its model, without its content."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: MessageId
    purpose: DashboardInferenceRequestPurpose
    turn: int = Field(ge=0)
    model_id: str
    requested_at: OccurredAt


class DashboardInferenceRequestPage(BaseModel):
    """The requests of one Inference, newest first, answered or not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress
    items: tuple[DashboardInferenceRequestRef, ...]
    next_before: MessageId | None


class DashboardRequestInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    text: str


class DashboardInferenceRequestView(DashboardInferenceRequestRef):
    """One request as the model received it, with secrets masked."""

    context_id: ContextId
    inference_id: InferenceAddress
    messages: tuple[DashboardProviderMessageView, ...]
    tools: tuple[JsonObject, ...]
    sections: dict[str, int] | None = None
    inputs: tuple[DashboardRequestInput, ...] = ()
    guides: tuple[str, ...] = ()
    memory_hits: tuple[str, ...] = ()
    media: tuple[JsonObject, ...] = ()
    kept_steps: tuple[int, ...] = ()
    leaving: tuple[str, ...] = ()
    unshown: tuple[str, ...] = ()


class DashboardInferenceTurnPage(BaseModel):
    """The turns of one Inference, read from its records on request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress
    cursor: MessageLogCursor
    observed_at: OccurredAt
    items: tuple[DashboardInferenceTurnView, ...]
    next_after: int | None

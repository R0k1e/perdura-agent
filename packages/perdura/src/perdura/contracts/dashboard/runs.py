"""Native Dashboard invocation and recorded execution references."""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.contracts.dashboard.run_configuration import DashboardRunConfigurationView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class DashboardRunFailureCause(StrEnum):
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


class DashboardStepRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    step_id: StepId


class DashboardRunSummaryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    # The display name: a recorded name, else the caller's, else the
    # trigger excerpt. `name_source` is set only for a recorded name.
    name: str
    name_source: RunNameSource | None = None
    # An excerpt of the Message a conversation Run answers.
    trigger_excerpt: str | None = None
    phase: RunPhase
    admitted_at: OccurredAt
    started_at: OccurredAt | None = None
    settled_at: OccurredAt | None = None
    wait_reason: str | None = None
    # The Agent's reported reason or a redacted, bounded diagnostic line.
    failure: str | None = None
    # None for a run that did not fail, or failed with no recorded origin.
    failure_cause: DashboardRunFailureCause | None = None
    # The declared limit a `limit_reached` run reached, as its failure records it.
    failure_limit: RunLimit | None = None
    # Set when a failed model request ended the run.
    model_failure: DashboardModelFailureView | None = None

    @model_validator(mode="after")
    def _a_limit_belongs_to_a_limit_cause(self) -> DashboardRunSummaryView:
        if (
            self.failure_limit is not None
            and self.failure_cause is not DashboardRunFailureCause.LIMIT_REACHED
        ):
            raise ValueError("Only a run that reached a limit names one")
        return self


class DashboardRunListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    items: tuple[DashboardRunSummaryView, ...]
    next_cursor: MessageLogCursor | None = None

    @model_validator(mode="after")
    def valid_owners(self) -> DashboardRunListView:
        if any(item.context_id != self.context_id for item in self.items):
            raise ValueError("Run list contains a foreign Context")
        return self


class DashboardRunNamingUsageView(BaseModel):
    """What the Run's one naming inference cost; never a Step's usage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    total_cost: float = 0.0


class DashboardRunDetailView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    run: DashboardRunSummaryView
    step_count: int = Field(ge=0)
    # Exact references for the latest Step and the displayed namespace.
    steps: tuple[DashboardStepRef, ...]
    observed_namespace_step: DashboardStepRef | None
    configuration: DashboardRunConfigurationView
    naming_usage: DashboardRunNamingUsageView | None = None

    @model_validator(mode="after")
    def valid_evidence_owner(self) -> DashboardRunDetailView:
        if self.configuration.lineage[-1].context_id != self.context_id:
            raise ValueError("Run configuration belongs to another Context")
        expected = (self.context_id, self.run_id)
        if (self.run.context_id, self.run.run_id) != expected:
            raise ValueError("Run detail summary has a different owner")
        if len(self.steps) > self.step_count:
            raise ValueError("Run detail has more Step references than recorded Steps")
        if any((step.context_id, step.run_id) != expected for step in self.steps):
            raise ValueError("Recorded Step belongs to a different execution")
        if (
            self.observed_namespace_step is not None
            and self.observed_namespace_step not in self.steps
        ):
            raise ValueError("Observed namespace must name this Run's recorded Step")
        return self


class DashboardRunEventKind(StrEnum):
    KEEPALIVE = "keepalive"
    STEP_STARTED = "step_started"
    STEP_SETTLED = "step_settled"
    PHASE_CHANGED = "phase_changed"
    IDLE = "idle"


class DashboardRunStepTextOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    text: str
    total_characters: int = Field(ge=0)
    omitted_characters: int = Field(ge=0)


class DashboardRunExecutionEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: DashboardRunEventKind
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
    wait_reason: RunWaitReason | None = None
    idle_reason: RunIdleReason | None = None
    step_text_output: DashboardRunStepTextOutput | None = None
    cursor: MessageLogCursor

"""CodeRuns, the Operations they committed and the variables they left.

A CodeRun is one program the runtime executed, whoever submitted it. An
execution recorded as a Step is served as the CodeRun it was: one program of
its Inference.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, NewType

from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.data_plane_observation import CheckpointOmissionKind
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.observability import FailedModelCallsView
from perdura.abi.tool.handle_status import ReferenceState, ResultState, SessionState
from perdura.contracts.dashboard.filesystem import DashboardRecordedFileTouch
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    SubscriptionId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field

DashboardCodeRunId = NewType("DashboardCodeRunId", str)
"""The identity a CodeRun is opened by; nothing orders by it or parses it."""


class _CodeRunView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


@unique
class DashboardCodeRunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # The process stopped under it; what it had done may be unknown.
    INTERRUPTED = "interrupted"
    # It ended by asking for a new Inference to decide.
    NEEDS_DECISION = "needs_decision"
    # It ended, and the stored row that says how is damaged.
    UNREADABLE = "unreadable"


@unique
class DashboardCodeRunOrigin(StrEnum):
    INFERENCE = "inference"
    SUBSCRIPTION = "subscription"
    MAINTENANCE = "maintenance"


@unique
class DashboardCodeRunWakeKind(StrEnum):
    """What woke the execution: a message, a subscription event, code, or maintenance."""

    MESSAGE = "message"
    SUBSCRIPTION = "subscription"
    CODE = "code"
    MAINTENANCE = "maintenance"


class DashboardCodeRunNamespaceChangeCountsView(_CodeRunView):
    """Recorded per-class namespace changes when a CodeRun committed its namespace."""

    variables: int = Field(ge=0)
    functions: int = Field(ge=0)
    handles: int = Field(ge=0)


class DashboardCodeRunRef(_CodeRunView):
    context_id: ContextId
    # The Inference that submitted it; absent for subscription code.
    inference_id: InferenceAddress | None
    code_run_id: DashboardCodeRunId


@unique
class DashboardWorkTransitionKind(StrEnum):
    CREATED = "created"
    STARTED = "started"
    REVISED = "revised"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class DashboardWorkItemTransitionView(_CodeRunView):
    work_item_id: WorkItemId
    transition: DashboardWorkTransitionKind


class DashboardOperationRecordView(_CodeRunView):
    """One external action a CodeRun committed, as the ledger records it."""

    operation_id: str
    # The Operation this one was raised inside.
    parent_operation_id: str | None = None
    name: str
    # Absent while it has not settled.
    outcome: OperationOutcome | None
    certainty: OperationOutcomeCertainty
    # Bounded canonical-JSON excerpts of the recorded payloads.
    args_excerpt: str
    tool_call: bool = False
    result_excerpt: str | None = None
    error_summary: str | None = None
    # The statement that raised it, where the runtime recorded one.
    source_line: Annotated[int, Field(gt=0)] | None = None
    requested_at: OccurredAt | None = None
    duration_ms: float | None = Field(default=None, ge=0)
    # Whether this Operation reached outside the Context with a mutating effect.
    external_effect: bool
    # Messages it sent, in commit order.
    committed_message_ids: tuple[MessageId, ...] = ()


class DashboardOperationView(DashboardOperationRecordView):
    """One call, with the effects it raised in request order."""

    effects: tuple[DashboardOperationRecordView, ...] = ()


class DashboardTurnUsageView(_CodeRunView):
    model_id: str | None = None
    # Input tokens include the cached and cache-write ones.
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # The provider calls of the request, failed ones included; the tokens above
    # sum them all.
    model_call_count: int = Field(default=0, ge=0)
    failed_calls: FailedModelCallsView = Field(default_factory=FailedModelCallsView)


class DashboardCodeRunView(_CodeRunView):
    context_id: ContextId
    code_run_id: DashboardCodeRunId
    # Its number in its Context: what every surface orders and names it by.
    number: int = Field(ge=0)
    inference_id: InferenceAddress | None
    subscription_id: SubscriptionId | None = None
    origin: DashboardCodeRunOrigin
    wake_kind: DashboardCodeRunWakeKind
    title: str | None
    head_call: str | None = None
    status: DashboardCodeRunStatus
    submitted_at: OccurredAt
    started_at: OccurredAt | None
    settled_at: OccurredAt | None
    # The model request that submitted it; absent when none did.
    usage: DashboardTurnUsageView | None = None
    inference_ms: int | None = Field(default=None, ge=0)
    execution_ms: int | None = Field(default=None, ge=0)
    operations: tuple[DashboardOperationView, ...] = ()
    work_item_transitions: tuple[DashboardWorkItemTransitionView, ...] = ()
    namespace_change_counts: DashboardCodeRunNamespaceChangeCountsView | None = None
    error: str | None = None


class DashboardCodeRunPage(_CodeRunView):
    """A Context's CodeRuns by number, or one Inference's."""

    context_id: ContextId
    inference_id: InferenceAddress | None = None
    items: tuple[DashboardCodeRunView, ...]
    total: int = Field(ge=0)
    next_after: int | None


class DashboardTextOutputView(_CodeRunView):
    text: str
    # Characters left out of `text`; None when some were and nothing counted
    # how many.
    omitted_characters: int | None = Field(default=0, ge=0)


class DashboardCodeRunErrorView(_CodeRunView):
    summary: str
    category: str | None = None
    exception_type: str | None = None
    location: str | None = None
    traceback: str | None = None
    # Source lines that ran before the failing one, where it was recorded.
    executed_line_count: Annotated[int, Field(ge=0)] | None = None
    model_failure: DashboardModelFailureView | None = None
    failure_code: str | None = None


class DashboardCodeRunStopPointView(_CodeRunView):
    """Where the code was when its process stopped running it."""

    line: int | None = None
    text: str | None = None
    waiting_for: str | None = None


class DashboardNamespaceDeltaKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class DashboardVariableChange(_CodeRunView):
    name: str
    kind: DashboardNamespaceDeltaKind
    type_label: str
    previous: str | None
    current: str | None


class DashboardHandleChange(_CodeRunView):
    name: str
    kind: DashboardNamespaceDeltaKind
    type_label: str
    previous: JsonObject | None
    current: JsonObject | None


class DashboardNamespaceChanges(_CodeRunView):
    variables: tuple[DashboardVariableChange, ...]
    handles: tuple[DashboardHandleChange, ...]
    omitted: int = Field(ge=0)


class DashboardCodeRunDetailView(_CodeRunView):
    namespace_changes: DashboardNamespaceChanges | None = None
    code_run: DashboardCodeRunView
    cursor: MessageLogCursor
    observed_at: OccurredAt
    code: str | None
    # The bounded value of the last expression.
    value: str | None = None
    stdout: DashboardTextOutputView | None = None
    stderr: DashboardTextOutputView | None = None
    error: DashboardCodeRunErrorView | None = None
    stopped_at: DashboardCodeRunStopPointView | None = None
    # Why it asked for a new Inference.
    decision_reason: str | None = None
    finish_reason: str | None = None


class DashboardCodeRunFilesView(_CodeRunView):
    """The recorded file requests of one CodeRun and the writes it captured."""

    context_id: ContextId
    code_run_id: DashboardCodeRunId
    touched_files: tuple[DashboardRecordedFileTouch, ...]
    touched_file_count: int = Field(ge=0)
    touched_files_truncated: bool
    changes: tuple[CapturedFileChange, ...]


@unique
class DashboardPromptRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class DashboardReplayedCallView(_CodeRunView):
    """One call an assistant message replayed: its id, name and code."""

    call_id: str
    name: str
    code: str


class DashboardProviderMessageView(_CodeRunView):
    """One exact recorded Provider message, structure preserved."""

    role: DashboardPromptRole
    content: str | tuple[JsonObject, ...]
    tool_calls: tuple[DashboardReplayedCallView, ...]
    tool_call_id: str | None


class DashboardCodeRunPromptView(_CodeRunView):
    """The exact messages the model read before it submitted this CodeRun."""

    context_id: ContextId
    code_run_id: DashboardCodeRunId
    # A released Step recorded its mailbox beside the rendered text.
    inputs: tuple[AgentVisibleMessage, ...] = ()
    # Absent when no prompt was recorded for it.
    messages: tuple[DashboardProviderMessageView, ...] | None


class DashboardNamespaceVariableView(_CodeRunView):
    created_by: DashboardCodeRunId | None = None
    writes: int | None = Field(default=None, ge=1)
    name: str
    type_label: str
    excerpt: str
    estimated_bytes: int = Field(ge=0)
    oversized: bool = False
    # False when the last namespace checkpoint omitted this variable.
    saved: bool = True
    unsaved_kind: CheckpointOmissionKind | None = None
    unsaved_detail: str | None = None
    unsaved_buffer_bytes: int | None = Field(default=None, ge=1)
    unsaved_limit_bytes: int | None = Field(default=None, ge=0)
    # The CodeRun that last wrote it, where the runtime recorded one.
    written_by: DashboardCodeRunRef | None = None
    written_by_title: str | None = None


class DashboardNamespaceFunctionView(_CodeRunView):
    name: str
    signature: str
    documentation: str
    written_by: DashboardCodeRunRef | None = None
    written_by_title: str | None = None


class DashboardNamespaceHandleView(_CodeRunView):
    name: str
    type_label: str
    lifecycle: str
    states: str
    reference: ReferenceState = ReferenceState.PRESENT
    session: SessionState | None = None
    result: ResultState | None = None
    identity: JsonObject = Field(default_factory=dict)
    details: JsonObject = Field(default_factory=dict)
    operation_outcome: OperationOutcome | None = None
    # When the Handle's backing object was created or requested; absent when unknown.
    since: OccurredAt | None = None
    open: bool = True


class DashboardRemovedVariable(_CodeRunView):
    name: str
    created_by: DashboardCodeRunId | None
    removed_by: DashboardCodeRunId
    writes: int = Field(ge=1)


class DashboardNamespaceView(_CodeRunView):
    """The Python namespace as the last CodeRun that committed it left it."""

    context_id: ContextId
    cursor: MessageLogCursor
    observed_at: OccurredAt
    # Absent before any CodeRun committed a namespace.
    left_by: DashboardCodeRunRef | None
    variables: tuple[DashboardNamespaceVariableView, ...] = ()
    removed: tuple[DashboardRemovedVariable, ...] = ()
    functions: tuple[DashboardNamespaceFunctionView, ...] = ()
    handles: tuple[DashboardNamespaceHandleView, ...] = ()
    total_bytes: int = Field(default=0, ge=0)
    oversized_resident_bytes: int = Field(default=1_000_000, ge=1)


__all__ = [
    "DashboardCodeRunDetailView",
    "DashboardCodeRunErrorView",
    "DashboardCodeRunFilesView",
    "DashboardCodeRunId",
    "DashboardCodeRunNamespaceChangeCountsView",
    "DashboardCodeRunOrigin",
    "DashboardCodeRunPage",
    "DashboardCodeRunPromptView",
    "DashboardCodeRunRef",
    "DashboardCodeRunStatus",
    "DashboardCodeRunStopPointView",
    "DashboardCodeRunView",
    "DashboardCodeRunWakeKind",
    "DashboardNamespaceFunctionView",
    "DashboardNamespaceHandleView",
    "DashboardNamespaceVariableView",
    "DashboardNamespaceView",
    "DashboardOperationRecordView",
    "DashboardOperationView",
    "DashboardPromptRole",
    "DashboardProviderMessageView",
    "DashboardReplayedCallView",
    "DashboardTextOutputView",
    "DashboardTurnUsageView",
    "DashboardWorkItemTransitionView",
    "DashboardWorkTransitionKind",
]

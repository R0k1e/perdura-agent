"""Plane-neutral immutable execution measurements and runtime observations."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.process_boundary import (
    FileEnforcementStrength,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    SandboxMode,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.json import JsonObject
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class ObservedRunPhase(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ToolStatisticsRowView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    call_count: int = Field(ge=1)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    total_duration_ms: float = Field(ge=0.0)
    mean_duration_ms: float = Field(ge=0.0)
    p95_duration_ms: float = Field(ge=0.0)


class UsageTotalsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    uncached_input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    realized_hit_step_count: int = Field(ge=0)
    cache_hit_rate: float = Field(ge=0.0, le=1.0)
    total_cost: float = Field(ge=0.0)
    cost_basis: CostBasis


class ToolTotalsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_count: int = Field(ge=0)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    by_name: tuple[ToolStatisticsRowView, ...] = ()


class RunObservabilitySummaryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    status: ObservedRunPhase
    usage: UsageTotalsView
    tools: ToolTotalsView
    compute_ms: int | None = Field(default=None, ge=0)
    failed_step_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    error_count: int = Field(ge=0)


class ContextObservabilityView(BaseModel):
    """One Context's execution telemetry: usage, tool, and failure totals.

    Composed from every Run's `RunObservabilitySummaryView` by
    `ObservabilityQueryProvider.context_summary`
    (`perdura.infra.diagnostics.observability_query`), which is the single
    computation authority this view is derived from. The native Dashboard
    `GET /ui-api/v1/contexts/{context_id}/observability` route returns it unwrapped.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_count: int = Field(ge=0)
    step_count: int = Field(ge=0)
    failed_run_count: int = Field(ge=0)
    failed_step_count: int = Field(ge=0)
    usage: UsageTotalsView
    tools: ToolTotalsView
    warning_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    state_bytes: StoreBytesView
    subtree_state_bytes: StoreBytesView
    subtree_context_count: int = Field(ge=1)
    runs: tuple[RunObservabilitySummaryView, ...] = ()


class TraceSummary(BaseModel, frozen=True):
    """Trace identity uses opaque OpenTelemetry protocol text."""

    trace_id: str
    root_name: str
    context_id: ContextId | None
    run_id: RunId | None
    start_ns: int
    duration_ns: int
    span_count: int
    status: str


class SpanRecord(BaseModel, frozen=True):
    """Span and trace identities use opaque OpenTelemetry protocol text."""

    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    start_ns: int
    end_ns: int
    duration_ns: int
    status_code: str
    status_message: str
    service_name: str
    context_id: ContextId | None
    run_id: RunId | None
    attributes: JsonObject


class UsageSummaryView(BaseModel):
    model_config = ConfigDict(frozen=True)

    step_count: int = 0
    realized_hit_step_count: int = 0
    total_input_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_cache_write_input_tokens: int = 0
    total_uncached_input_tokens: int = 0
    total_output_tokens: int = 0
    cache_hit_rate: float = 0.0
    total_cost: float = 0.0
    cost_basis: CostBasis = CostBasis.NONE
    includes_subscription: bool = False


class UsageHistoryBucketView(BaseModel):
    model_config = ConfigDict(frozen=True)

    bucket_start: str
    step_count: int = 0
    realized_hit_step_count: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    uncached_input_tokens: int = 0
    output_tokens: int = 0
    cache_hit_rate: float = 0.0


class UsageModelRowView(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str = ""
    model_name: str = ""
    step_count: int = 0
    realized_hit_step_count: int = 0
    total_input_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_cache_write_input_tokens: int = 0
    cache_hit_rate: float = 0.0
    total_cost: float = 0.0
    cost_basis: CostBasis = CostBasis.NONE
    includes_subscription: bool = False


class UsageUnstablePrefixRowView(BaseModel):
    model_config = ConfigDict(frozen=True)

    context_id: ContextId
    run_id: RunId
    provider: str = ""
    model_name: str = ""
    stable_prefix_fingerprint_count: int = 0
    realized_hit_step_count: int = 0
    cache_hit_rate: float = 0.0


class UsageStepModeView(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: StepMode
    inference_count: int
    cache_hit_rate: float | None
    cache_write_rate: float | None


class UsageView(BaseModel):
    """Every usage view the dashboard renders, from one derivation.

    The views describe the same observations from different angles and are
    always displayed together, so they are produced by one pass and returned
    by one read rather than by independent scans that could disagree.
    """

    model_config = ConfigDict(frozen=True)

    summary: UsageSummaryView
    history: tuple[UsageHistoryBucketView, ...] = ()
    by_model: tuple[UsageModelRowView, ...] = ()
    by_step_mode: tuple[UsageStepModeView, ...] = ()
    unstable_prefixes: tuple[UsageUnstablePrefixRowView, ...] = ()


@unique
class AttentionKind(StrEnum):
    STEP_ERROR = "step_error"
    TOOL_FAILURE = "tool_failure"
    DIAGNOSTIC = "diagnostic"
    CONTEXT_UNAVAILABLE = "context_unavailable"


@unique
class ContextUnavailableCause(StrEnum):
    """Why a Context owner cannot open, as a person can act on it."""

    # The Context pins a Plugin package the Instance Catalog does not hold.
    DEFINITION_PIN_UNAVAILABLE = "definition_pin_unavailable"
    # The Context's parent cannot open, so its lineage cannot be resolved.
    PARENT_UNAVAILABLE = "parent_unavailable"
    OWNER_FAILED = "owner_failed"


@unique
class ContextOwnerFailure(StrEnum):
    """What failed when an owner_failed Context's owner stopped.

    Read from the owner's first failure and the step it was taking; the
    exception itself stays in the Host log.
    """

    # Its stored records failed validation while the owner opened them.
    RECORDS_INVALID = "records_invalid"
    # A Plugin bound to it failed to load while the owner opened.
    PLUGIN_FAILED = "plugin_failed"
    # Its store could not be opened, read or written.
    STORE_FAILED = "store_failed"
    OTHER = "other"


class AttentionGroupView(BaseModel):
    """Every occurrence of one recurring failure, stated once.

    Occurrences collapse where the complete set exists rather than at a reader
    holding a truncated page, so `occurrence_count` counts what happened and
    not what was returned.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AttentionKind
    severity: RuntimeDiagnosticSeverity
    # Absent for an observation recorded without a Run, which no reader can
    # resolve to an owning Context. Such a group is stated and reaches nothing.
    context_id: ContextId | None = None
    run_id: RunId | None = None
    # The owning Run's own name, resolved where the Context state that defines it
    # is already open. A reader deciding what to handle reads a name; an
    # opaque identity would make them open the Run to find out what it is.
    run_name: str | None = None
    # What makes these occurrences one group within their Run and kind: the
    # recorded terminal error summary, the failing tool name, or the diagnostic
    # code. `summary` is the newest occurrence's own recorded sentence, which
    # for a Step error is the same string in its other role.
    subject: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    occurrence_count: int = Field(ge=1)
    # The real recorded clock, absent when no occurrence carried one. Unknown
    # is rendered as unknown and sorts oldest; it is never substituted.
    first_occurred_at: float | None = None
    last_occurred_at: float | None = None
    # The Step of the newest occurrence. Absent for an observation recorded
    # without a Step, which is a Run-level fact rather than a Step-level one.
    latest_step_seq: int | None = Field(default=None, ge=0)
    latest_step_id: StepId | None = None
    # A context_unavailable group names the Context that cannot open, which is
    # this Context or, for parent_unavailable, its ancestor, and why.
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    plugins: tuple[str, ...] | None = None
    # The typed facts a reader words the group from in its own language; the
    # recorded `summary` is the developer's sentence beside them. A Step error
    # carries its error category, the code of the operation failure that ended
    # it and its failed model request's provider code and exhausted attempts;
    # a diagnostic carries its code and, for an inference failure, the
    # provider code it recorded.
    diagnostic_code: RuntimeDiagnosticCode | None = None
    error_category: str | None = None
    failure_code: str | None = None
    provider_code: ProviderErrorCode | None = None
    attempts: int | None = Field(default=None, ge=1)
    # A later Run of the same Context succeeded. The group stays listed as
    # history and no longer counts as needing handling.
    superseded: bool = False


class RuntimeProcessBoundaryView(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: ProcessBoundaryKind
    mode: SandboxMode = SandboxMode.WORKSPACE_WRITE
    isolation_released: bool = False
    guarantees: tuple[ProcessBoundaryGuarantee, ...]
    degradation_code: ProcessBoundaryDegradationCode | None = None
    degradation_detail: str | None = None
    # Structured, always-populated reading of how strongly this boundary
    # confines files: STRICT when FILESYSTEM_ISOLATION holds (bwrap or
    # Seatbelt), DEGRADED_PYTHON_ONLY otherwise, including Linux managed
    # degraded. The mechanism behind a given reading is named in
    # ``degradation_detail``, not here.
    file_enforcement: FileEnforcementStrength


class RuntimeContextCountersView(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    open: int
    closed: int


class RuntimeRunCountersView(BaseModel):
    model_config = ConfigDict(frozen=True)

    running: int
    suspended: int
    total: int


class RuntimeStepCountersView(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    # Steps that did measurable work today, counted by the real syscall clocks.
    # Step lifecycle clocks are propagated from the Message that enabled the
    # Step, so they date the cause rather than the work and cannot bucket it.
    active_today: int


class RuntimeProcessView(BaseModel):
    """What the host process and its sandbox children are consuming now."""

    model_config = ConfigDict(frozen=True)

    pid: int
    rss_bytes: int
    vms_bytes: int
    cpu_percent: float
    agents_rss_bytes: int = 0
    system_total_bytes: int = 0


class StoreBytesView(BaseModel):
    """Logical bytes under one store root, read on request, or why not.

    Logical bytes are the sizes of regular files, a hard-linked inode counted
    once, with no symbolic link followed. A measurement that failed carries
    its reason and no figure; it is never reported as zero.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    bytes: int | None = Field(default=None, ge=0)
    sampled_at: str
    unavailable_reason: str | None = None

    @model_validator(mode="after")
    def _one_answer(self) -> StoreBytesView:
        if (self.bytes is None) == (self.unavailable_reason is None):
            raise ValueError(
                "StoreBytesView carries either a figure or the reason it has none"
            )
        return self


class CacheRootUsageView(BaseModel):
    """One Instance cache root and the bytes under it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str = Field(min_length=1)
    usage: StoreBytesView


class RuntimeStorageView(BaseModel):
    """State, cache and the host-wide Task-environment cache, each on its own line.

    `state_bytes` is every Context root together. The shared Task-environment
    cache serves every Instance of the host and is attributed to no Context.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    state_bytes: StoreBytesView
    cache_roots: tuple[CacheRootUsageView, ...]
    shared_task_environment_bytes: StoreBytesView


@unique
class RuntimeStartupPhaseName(StrEnum):
    CONFIG_LOAD = "config_load"
    PLUGIN_DECLARATION = "plugin_declaration"
    BROWSER_PROBE = "browser_probe"
    PROCESS_BOUNDARY = "process_boundary"
    STORE_OPEN = "store_open"
    STORE_RECOVER = "store_recover"
    PROVIDER_INIT = "provider_init"
    HTTP_READY = "http_ready"


class RuntimeStartupPhaseView(BaseModel):
    """One named Host-startup interval recorded in this process."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: RuntimeStartupPhaseName
    duration_ns: int = Field(ge=0)
    start_ns: int = Field(ge=0)
    end_ns: int = Field(ge=0)

    @model_validator(mode="after")
    def _end_at_or_after_start(self) -> RuntimeStartupPhaseView:
        if self.end_ns < self.start_ns:
            raise ValueError("RuntimeStartupPhaseView end_ns precedes start_ns")
        if self.duration_ns != self.end_ns - self.start_ns:
            raise ValueError(
                "RuntimeStartupPhaseView duration_ns is not end_ns - start_ns"
            )
        return self


class RuntimeStartupView(BaseModel):
    """This process's last Host start, as recorded phase intervals.

    ``duration_ns`` is the envelope from the earliest phase start to the latest
    phase end. Named phases may overlap; their durations are not a partition.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    duration_ns: int = Field(ge=0)
    phases: tuple[RuntimeStartupPhaseView, ...]


class RuntimeStatsView(BaseModel):
    """Runtime facts read at one instant.

    Tokens and cost are not here: they are derived from recorded inferences
    and answered by the usage view, which is their single authority.
    """

    model_config = ConfigDict(frozen=True)

    contexts: RuntimeContextCountersView
    runs: RuntimeRunCountersView
    steps: RuntimeStepCountersView
    process: RuntimeProcessView
    process_boundary: RuntimeProcessBoundaryView
    storage: RuntimeStorageView
    startup: RuntimeStartupView
    uptime_seconds: float
    timestamp: str


@unique
class ObservedStepTerminalKind(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    CANCELLED = "cancelled"


class TextSizeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    characters: int = Field(ge=0)
    utf8_bytes: int = Field(ge=0)


class TextSizeDeltaView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    current: TextSizeView
    character_delta: int
    utf8_byte_delta: int


class NamespaceCategoryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = Field(ge=0)
    count_delta: int
    rendered_size: TextSizeDeltaView


class NamespaceObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool
    functions: NamespaceCategoryView | None = None
    handles: NamespaceCategoryView | None = None
    variables: NamespaceCategoryView | None = None


class MailboxObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    structured_sections_available: bool
    message_count: int = Field(ge=0)
    source_message_count: int = Field(ge=0)
    meta: TextSizeDeltaView | None = None
    data: TextSizeDeltaView | None = None
    guide: TextSizeDeltaView | None = None
    memory: TextSizeDeltaView | None = None
    total: TextSizeDeltaView


class ContextObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    static_prompt: TextSizeDeltaView
    data_plane: TextSizeDeltaView
    retained_history: TextSizeDeltaView
    current_mailbox: TextSizeDeltaView
    provider_messages: TextSizeDeltaView


class StepUsageObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    model_name: str
    input_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    uncached_input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_hit_rate: float = Field(ge=0.0, le=1.0)
    realized_cache_hit: bool
    total_cost: float = Field(ge=0.0)
    cost_basis: CostBasis
    stable_prefix_fingerprint: str


class StepToolsObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_count: int = Field(ge=0)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    by_name: tuple[ToolStatisticsRowView, ...] = ()


class StepTimingObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_ms: int | None = Field(default=None, ge=0)
    execution_ms: int | None = Field(default=None, ge=0)
    prepare_ms: int | None = Field(default=None, ge=0)
    decision_ms: int | None = Field(default=None, ge=0)


class StepResourceObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_cpu_ms: int | None = Field(default=None, ge=0)
    system_cpu_ms: int | None = Field(default=None, ge=0)
    max_rss_kb: int | None = Field(default=None, ge=0)


class TelemetryAvailabilityView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    retained: bool
    trace_id: str | None = None


class StepTerminalObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ObservedStepTerminalKind | None
    error_category: str | None = None
    error_summary: str | None = None
    error_location: str | None = None


class StepObservationView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    step_seq: int = Field(ge=0)
    terminal: StepTerminalObservationView
    context: ContextObservationView | None
    namespace: NamespaceObservationView | None
    mailbox: MailboxObservationView | None
    usage: StepUsageObservationView | None
    tools: StepToolsObservationView
    timing: StepTimingObservationView
    resources: StepResourceObservationView
    telemetry: TelemetryAvailabilityView
    diagnostics: tuple[RuntimeDiagnosticRecord, ...] = ()
    warning_count: int = Field(default=0, ge=0)
    error_count: int = Field(default=0, ge=0)
    trace_id: str | None = None


class RunObservabilityView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: RunObservabilitySummaryView
    steps: tuple[StepObservationView, ...] = ()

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
from perdura.abi.json import JsonObject, is_string_object_dict
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.plugin.provider_usage import ProviderErrorCode
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticSeverity,
)
from perdura.primitive.identities import ContextId, InferenceAddress
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


@unique
class ObservedInferencePhase(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class OperationStatisticsRowView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    call_count: int = Field(ge=1)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    total_duration_ms: float = Field(ge=0.0)
    mean_duration_ms: float = Field(ge=0.0)
    p95_duration_ms: float = Field(ge=0.0)


class InterruptedCallReason(StrEnum):
    """Why a provider call without an answer or a provider error ended."""

    # A cancel, a pause or a Host stop ended it, or the runtime failed.
    INTERRUPTED = "interrupted"


# How a call that gave its request no answer ended.
FailedCallReason = ProviderErrorCode | InterruptedCallReason


class FailedCallReasonView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Absent for a call recorded before reasons were kept.
    reason: FailedCallReason | None = None
    call_count: int = Field(ge=1)


class MeasuredCostView(BaseModel):
    """What the calls with reported usage cost, whatever other calls lack.

    The full cost beside this view is unknown as soon as one call reported no
    usage; this one leaves those calls out. The cost is absent when no call was
    measured or a measured one has no price.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_cost: float | None = Field(default=None, ge=0.0)
    cost_basis: CostBasis = CostBasis.NONE
    # Absent where the source does not state it, such as the usage file.
    includes_subscription: bool | None = None


class FailedModelCallsView(BaseModel):
    """The provider calls that did not give their request its answer.

    A total beside this view already includes these calls. The reason is the
    code the call was recorded with; not every one is a provider error.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_count: int = Field(default=0, ge=0)
    # Calls whose provider reported no usage. Nothing is estimated for them.
    unmeasured_call_count: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    # The cost of the measured calls; absent when none was measured or one of
    # them has no price.
    total_cost: float | None = Field(default=None, ge=0.0)
    cost_basis: CostBasis = CostBasis.NONE
    by_reason: tuple[FailedCallReasonView, ...] = ()


class UsageTotalsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Every provider call, failed ones included, and so in each total below.
    model_call_count: int = Field(default=0, ge=0)
    unmeasured_call_count: int = Field(default=0, ge=0)
    failed_calls: FailedModelCallsView = Field(default_factory=FailedModelCallsView)
    input_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    uncached_input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    # Model calls the provider served from its cache in part.
    cache_hit_count: int = Field(ge=0)
    cache_hit_rate: float = Field(ge=0.0, le=1.0)
    total_cost: float = Field(ge=0.0)
    cost_basis: CostBasis
    includes_subscription: bool = False
    measured_cost: MeasuredCostView = Field(default_factory=MeasuredCostView)


class OperationTotalsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_count: int = Field(ge=0)
    succeeded_count: int = Field(ge=0)
    failed_count: int = Field(ge=0)
    by_name: tuple[OperationStatisticsRowView, ...] = ()


class InferenceObservabilitySummaryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress
    status: ObservedInferencePhase
    admitted_at: float | None = None
    usage: UsageTotalsView
    operations: OperationTotalsView
    compute_ms: int | None = Field(default=None, ge=0)
    model_ms: int | None = Field(default=None, ge=0)
    code_ms: int | None = Field(default=None, ge=0)
    code_run_count: int = Field(ge=0)
    failed_code_run_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    error_count: int = Field(ge=0)


class ContextObservabilityView(BaseModel):
    """One Context's execution telemetry: usage, Operation, and failure totals.

    Composed from every Inference's `InferenceObservabilitySummaryView` by
    `ObservabilityQueryProvider.context_summary`
    (`perdura.infra.diagnostics.observability_query`), which is the single
    computation authority this view is derived from. The native Dashboard
    `GET /ui-api/v1/contexts/{context_id}/observability` route returns it unwrapped.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_count: int = Field(ge=0)
    # Includes the CodeRuns subscriptions submitted, which no Inference owns.
    code_run_count: int = Field(ge=0)
    failed_inference_count: int = Field(ge=0)
    failed_code_run_count: int = Field(ge=0)
    usage: UsageTotalsView
    operations: OperationTotalsView
    model_ms: int | None = Field(default=None, ge=0)
    code_ms: int | None = Field(default=None, ge=0)
    warning_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    state_bytes: StoreBytesView
    subtree_state_bytes: StoreBytesView
    subtree_context_count: int = Field(ge=1)
    inferences: tuple[InferenceObservabilitySummaryView, ...] = ()
    next_after: int | None = Field(default=None, ge=0)


class TraceSummary(BaseModel, frozen=True):
    """Trace identity uses opaque OpenTelemetry protocol text."""

    trace_id: str
    root_name: str
    context_id: ContextId | None
    inference_id: InferenceAddress | None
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
    inference_id: InferenceAddress | None = Field(
        validation_alias=AliasChoices("inference_id", "run_id")
    )
    attributes: JsonObject

    @model_validator(mode="before")
    @classmethod
    def _exact_retained_address(cls, value: object) -> object:
        if (
            is_string_object_dict(value)
            and "run_id" in value
            and "inference_id" in value
            and value["run_id"] != value["inference_id"]
        ):
            raise ValueError("Conflicting recorded Inference addresses")
        return value


class UsageSummaryView(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Every provider call, failed ones included, and so in each total below.
    model_call_count: int = 0
    unmeasured_call_count: int = 0
    failed_calls: FailedModelCallsView = Field(default_factory=FailedModelCallsView)
    cache_hit_count: int = 0
    total_input_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_cache_write_input_tokens: int = 0
    total_uncached_input_tokens: int = 0
    total_output_tokens: int = 0
    cache_hit_rate: float = 0.0
    total_cost: float = 0.0
    cost_basis: CostBasis = CostBasis.NONE
    includes_subscription: bool = False
    measured_cost: MeasuredCostView = Field(default_factory=MeasuredCostView)


class UsageHistoryBucketView(BaseModel):
    model_config = ConfigDict(frozen=True)

    bucket_start: str
    model_call_count: int = 0
    failed_call_count: int = 0
    cache_hit_count: int = 0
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
    model_call_count: int = 0
    unmeasured_call_count: int = 0
    failed_calls: FailedModelCallsView = Field(default_factory=FailedModelCallsView)
    cache_hit_count: int = 0
    total_input_tokens: int = 0
    total_cached_input_tokens: int = 0
    total_cache_write_input_tokens: int = 0
    cache_hit_rate: float = 0.0
    total_cost: float = 0.0
    cost_basis: CostBasis = CostBasis.NONE
    includes_subscription: bool = False
    measured_cost: MeasuredCostView = Field(default_factory=MeasuredCostView)


class CacheShareView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int
    read_share: float | None
    write_share: float | None


class UnstablePrefixView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: str
    inference_id: str
    model_id: str | None


class UsageView(BaseModel):
    """Every usage view the dashboard renders, from one derivation.

    The views describe the same observations from different angles and are
    always displayed together, so they are produced by one pass and returned
    by one read rather than by independent scans that could disagree.
    """

    model_config = ConfigDict(frozen=True)

    summary: UsageSummaryView
    ordinary: CacheShareView | None = None
    maintenance: CacheShareView | None = None
    unstable_prefixes: tuple[UnstablePrefixView, ...] = ()
    history: tuple[UsageHistoryBucketView, ...] = ()
    by_model: tuple[UsageModelRowView, ...] = ()


class InstanceUsageTotalsView(BaseModel):
    """Model calls and what they spent; the cost is absent when not all priced."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Every provider call, failed ones included.
    model_call_count: int = Field(default=0, ge=0)
    # Both are absent when an hour in the total was written before they were
    # counted; that hour counts one call per request.
    unmeasured_call_count: int | None = Field(default=None, ge=0)
    failed_calls: FailedModelCallsView | None = None
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_cost: float | None = None
    cost_basis: CostBasis = CostBasis.NONE
    measured_cost: MeasuredCostView = Field(default_factory=MeasuredCostView)


class WorkspaceUsageView(BaseModel):
    """One workspace, or Personal, with the Contexts below it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    title: str | None = None
    context_count: int = Field(ge=1)
    usage: InstanceUsageTotalsView


class InstanceUsageHourView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hour_start: str
    usage: InstanceUsageTotalsView


class InstanceUsageReportView(BaseModel):
    """Usage of the Instance: all time, or the hours from `since` on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    since: str | None = None
    total: InstanceUsageTotalsView
    # The part of the total no Context made, such as model tests. Absent in the
    # report of one Context.
    outside_contexts: InstanceUsageTotalsView | None = None
    workspaces: tuple[WorkspaceUsageView, ...] = ()
    hours: tuple[InstanceUsageHourView, ...] = ()
    # Contexts whose store could not be read; their usage is not in the total.
    unavailable_context_ids: tuple[ContextId, ...] = ()


class ResourceSeriesView(BaseModel):
    """One measured quantity over the retained samples."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Absent for a quantity of the Instance.
    context_id: ContextId | None = None
    metric: str
    sample_count: int = Field(ge=1)
    first: int
    last: int
    # From the first to the last sample; absent for a single sample.
    slope_per_hour: float | None = None


class ResourceReportView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sample_count: int = Field(ge=0)
    first_at: str | None = None
    last_at: str | None = None
    series: tuple[ResourceSeriesView, ...] = ()


@unique
class AttentionKind(StrEnum):
    INFERENCE_ERROR = "inference_error"
    CODE_RUN_ERROR = "code_run_error"
    OPERATION_FAILURE = "operation_failure"
    DIAGNOSTIC = "diagnostic"
    CONTEXT_UNAVAILABLE = "context_unavailable"
    # An input starts nothing while the record that says what it may do is damaged.
    INPUT_WAITS = "input_waits"


@unique
class ContextUnavailableCause(StrEnum):
    """Why a Context owner cannot open, as a person can act on it."""

    # The Context pins a Plugin package the Instance Catalog does not hold.
    DEFINITION_PIN_UNAVAILABLE = "definition_pin_unavailable"
    # The Context's parent cannot open, so its lineage cannot be resolved.
    PARENT_UNAVAILABLE = "parent_unavailable"
    OWNER_FAILED = "owner_failed"
    # Its creation is recorded and not finished; nothing failed.
    BEING_CREATED = "being_created"


@unique
class ContextOwnerFailure(StrEnum):
    """What failed when an owner_failed Context's owner stopped.

    Read from the owner's first failure and what it was doing; the
    exception itself stays in the Host log.
    """

    # Its stored records failed validation while the owner opened them.
    RECORDS_INVALID = "records_invalid"
    # Its store could not be opened, read or written.
    STORE_FAILED = "store_failed"
    # The system refused its store without a reason; nothing shows damage.
    STORE_NOT_OPENED = "store_not_opened"
    # The Host ran out of a machine resource. The Context is intact.
    OPEN_FILES_EXHAUSTED = "open_files_exhausted"
    MEMORY_EXHAUSTED = "memory_exhausted"
    DISK_FULL = "disk_full"
    OTHER = "other"

    @property
    def is_tried_again(self) -> bool:
        """Whether the Host opens the Context again by itself, without a restart."""

        return self in (
            ContextOwnerFailure.STORE_NOT_OPENED,
            ContextOwnerFailure.OPEN_FILES_EXHAUSTED,
            ContextOwnerFailure.MEMORY_EXHAUSTED,
            ContextOwnerFailure.DISK_FULL,
        )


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
    inference_id: InferenceAddress | None = None
    # The owning Run's own name, resolved where the Context state that defines it
    # is already open. A reader deciding what to handle reads a name; an
    # opaque identity would make them open the Run to find out what it is.
    inference_name: str | None = None
    # What makes these occurrences one group within their Run and kind: the
    # recorded terminal error summary, the failing Operation's name, or the diagnostic
    # code. `summary` is the newest occurrence's own recorded sentence, which
    # for a CodeRun error is the same string in its other role.
    subject: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    occurrence_count: int = Field(ge=1)
    # The real recorded clock, absent when no occurrence carried one. Unknown
    # is rendered as unknown and sorts oldest; it is never substituted.
    first_occurred_at: float | None = None
    last_occurred_at: float | None = None
    # The CodeRun of the newest occurrence. Absent for an observation recorded
    # without one, which concerns its Inference or its Context.
    latest_code_run_number: int | None = Field(default=None, ge=0)
    latest_code_run_id: str | None = None
    # A context_unavailable group names the Context that cannot open, which is
    # this Context or, for parent_unavailable, its ancestor, and why.
    unavailable_context_id: ContextId | None = None
    cause: ContextUnavailableCause | None = None
    plugins: tuple[str, ...] | None = None
    # The typed facts a reader words the group from in its own language; the
    # recorded `summary` is the developer's sentence beside them. A CodeRun error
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


class RuntimeInferenceCountersView(BaseModel):
    model_config = ConfigDict(frozen=True)

    running: int
    suspended: int
    total: int


class RuntimeCodeRunCountersView(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int
    running: int
    # Settled since the start of today, UTC.
    settled_today: int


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
    inferences: RuntimeInferenceCountersView
    code_runs: RuntimeCodeRunCountersView
    process: RuntimeProcessView
    process_boundary: RuntimeProcessBoundaryView
    storage: RuntimeStorageView
    startup: RuntimeStartupView
    uptime_seconds: float
    timestamp: str


class InferenceDiagnosticView(BaseModel):
    """One runtime diagnostic recorded while an Inference or its CodeRun ran."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: RuntimeDiagnosticCode
    severity: RuntimeDiagnosticSeverity
    summary: str
    occurred_at: float
    code_run_id: str | None = None


@unique
class ObservedInferenceTurnStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    NEEDS_DECISION = "needs_decision"


class ObservedInferenceTurnView(BaseModel):
    """One model call of an execution and the CodeRun it submitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn: int = Field(ge=0)
    sections: dict[str, int] | None = None
    section_changes: dict[str, int] | None = None
    status: ObservedInferenceTurnStatus
    # Absent when the provider reported no usage for this turn; never 0 for unknown.
    input_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    cache_write_input_tokens: int | None = Field(default=None, ge=0)
    uncached_input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    model_ms: int | None = Field(default=None, ge=0)
    code_ms: int | None = Field(default=None, ge=0)
    code_run_id: str | None = None
    code_run_number: int | None = Field(default=None, ge=0)
    code_run_title: str | None = None
    error: str | None = None
    operation_count: int = Field(default=0, ge=0)
    failed_operation_count: int = Field(default=0, ge=0)


class InferenceObservabilityView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Present on the first page (`after is None`); omitted on later pages so
    # paging reads only the rows of that page.
    summary: InferenceObservabilitySummaryView | None = None
    diagnostics: tuple[InferenceDiagnosticView, ...] = ()
    turns: tuple[ObservedInferenceTurnView, ...] = ()
    total_turns: int = Field(default=0, ge=0)
    next_after: int | None = Field(default=None, ge=0)

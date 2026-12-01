"""Recorded Step inspection contracts under exact Context and Run ownership."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated

from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
)
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodSpec,
    HandleProtocolKind,
)
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    ModelId,
    OperationId,
    RunId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)


class _StepView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DashboardRunStepPage(_StepView):
    context_id: ContextId
    run_id: RunId
    items: tuple[DashboardRunStepView, ...]
    next_after: StepId | None


class DashboardContextStepPage(_StepView):
    """A workspace's Steps by their place in its conversation, across its Runs."""

    context_id: ContextId
    items: tuple[DashboardRunStepView, ...]
    total: int = Field(ge=0)
    next_after_seq: int | None


@unique
class DashboardWorkTransitionKind(StrEnum):
    CREATED = "created"
    STARTED = "started"
    REVISED = "revised"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    REF_ADDED = "ref_added"
    REF_REMOVED = "ref_removed"
    DEPENDENCY_ADDED = "dependency_added"
    DEPENDENCY_REMOVED = "dependency_removed"
    WAIT_REGISTERED = "wait_registered"
    WAIT_RESOLVED = "wait_resolved"


class DashboardToolCallAsyncResultView(_StepView):
    """A Tool syscall that had not settled when the Step that raised it ended.

    The syscall records which invocation raised it, so a result that
    arrives afterwards reaches its call by `invocation_key`. A result whose
    operation carries no `invocation_key` — a syscall raised outside a Tool
    scope, or one recorded before that attribution existed — is carried at Step
    level rather than attached to a call it cannot name. It is never
    reconstructed from `tool_name`.
    """

    operation_id: OperationId
    tool_name: str
    outcome: OperationOutcome | None = None
    outcome_certainty: OperationOutcomeCertainty
    # Absent while the operation has not settled; otherwise the settled value,
    # excerpted the way a Variable is, or the recorded failure summary.
    excerpt: str | None = None
    settled_at: float | None = None


class DashboardToolCallView(_StepView):
    invocation_key: str
    parent_invocation_key: str | None = None
    name: str
    status: str
    # Bounded canonical-JSON excerpts of the recorded JsonValue payloads. Whole
    # excerpts remain machine-readable; cut excerpts retain their exact marker.
    args_excerpt: str
    result_excerpt: str
    # The Agent statement that issued this call; absent for a Step with no
    # tracked code and for calls recorded before the line was carried.
    source_line: Annotated[int, Field(gt=0)] | None = None
    # Absent means the runtime could not measure it (no terminal timestamp
    # recorded), which is not the same as a zero-duration call.
    duration_ms: float | None = None
    error_summary: str | None = None
    outcome_certainty: OperationOutcomeCertainty = (
        OperationOutcomeCertainty.TERMINAL_RESULT
    )
    # Messages this call sent, in commit order. Read from the executor's own
    # record of what it posted, joined by `invocation_key` exactly as
    # `async_results` is; never parsed out of the syscall's free-form result,
    # whose key names vary by syscall and sometimes name the user's reply.
    # Empty for the calls that send nothing, which is most of them.
    committed_message_ids: tuple[MessageId, ...] = ()
    # Outcomes of syscalls this invocation raised that outlived the Step,
    # in recorded order — one call may be answered more than once.
    async_results: tuple[DashboardToolCallAsyncResultView, ...] = ()


class DashboardStepWorkItemTransitionView(_StepView):
    work_item_id: WorkItemId
    transition: DashboardWorkTransitionKind


@unique
class DashboardNamespaceDiffKind(StrEnum):
    """One variable/Handle's change between the previous and current Step."""

    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"


class DashboardNamespaceItemDiffView(_StepView):
    public_path: str
    kind: DashboardNamespaceDiffKind
    type_label: str
    current_excerpt: str | None = None
    previous_excerpt: str | None = None

    @model_validator(mode="after")
    def _validate_excerpt_shape(self) -> DashboardNamespaceItemDiffView:
        if self.kind is DashboardNamespaceDiffKind.ADDED and (
            self.current_excerpt is None or self.previous_excerpt is not None
        ):
            raise ValueError(
                "DashboardNamespaceItemDiffView: an added item carries a "
                "current_excerpt and no previous_excerpt"
            )
        if self.kind is DashboardNamespaceDiffKind.REMOVED and (
            self.previous_excerpt is None or self.current_excerpt is not None
        ):
            raise ValueError(
                "DashboardNamespaceItemDiffView: a removed item carries a "
                "previous_excerpt and no current_excerpt"
            )
        if self.kind is DashboardNamespaceDiffKind.CHANGED and (
            self.current_excerpt is None or self.previous_excerpt is None
        ):
            raise ValueError(
                "DashboardNamespaceItemDiffView: a changed item carries both "
                "a current_excerpt and a previous_excerpt"
            )
        return self


class DashboardNamespaceCategoryDiffView(_StepView):
    items: tuple[DashboardNamespaceItemDiffView, ...] = ()


class DashboardHandleDiffItemView(_StepView):
    public_path: str
    kind: DashboardNamespaceDiffKind
    previous: AgentDataPlaneHandleObservation | None = None
    current: AgentDataPlaneHandleObservation | None = None

    @model_validator(mode="after")
    def _validate_observation_shape(self) -> DashboardHandleDiffItemView:
        if self.kind is DashboardNamespaceDiffKind.ADDED and (
            self.current is None or self.previous is not None
        ):
            raise ValueError(
                "DashboardHandleDiffItemView: an added Handle requires current "
                "and forbids previous observation"
            )
        if self.kind is DashboardNamespaceDiffKind.REMOVED and (
            self.previous is None or self.current is not None
        ):
            raise ValueError(
                "DashboardHandleDiffItemView: a removed Handle requires previous "
                "and forbids current observation"
            )
        if self.kind is DashboardNamespaceDiffKind.CHANGED and (
            self.previous is None or self.current is None
        ):
            raise ValueError(
                "DashboardHandleDiffItemView: a changed Handle requires both "
                "previous and current observations"
            )
        observation = self.current or self.previous
        if observation is None or observation.public_path != self.public_path:
            raise ValueError(
                "DashboardHandleDiffItemView.public_path must match its Handle "
                f"observation; public_path={self.public_path!r}"
            )
        return self


class DashboardHandleDiffView(_StepView):
    items: tuple[DashboardHandleDiffItemView, ...] = ()
    omitted_count: int = Field(default=0, ge=0)


@unique
class DashboardWakeCategory(StrEnum):
    IM_DASHBOARD = "im_dashboard"
    IM = "im"
    OTHER_CONTEXT = "other_context"
    EVENT = "event"
    SYSTEM = "system"


@unique
class DashboardStepEntryState(StrEnum):
    INITIAL = "initial"
    CONTINUATION = "continuation"
    HISTORICAL_UNAVAILABLE = "historical_unavailable"


class DashboardWakeInputView(_StepView):
    message_id: MessageId = Field(
        description="Opaque identity of the recorded input, including scoped notice and receipt identities."
    )
    category: DashboardWakeCategory
    sender: str
    preview: str


class DashboardStepWakeTriggerView(_StepView):
    """All admitted wake inputs and their deterministic source categories."""

    categories: tuple[DashboardWakeCategory, ...] = ()
    inputs: tuple[DashboardWakeInputView, ...] = ()
    entry_state: DashboardStepEntryState | None = None

    @model_validator(mode="after")
    def _validate_wake_shape(self) -> DashboardStepWakeTriggerView:
        input_ids = tuple(item.message_id for item in self.inputs)
        if len(input_ids) != len(set(input_ids)):
            raise ValueError(
                "DashboardStepWakeTriggerView.inputs must have unique MessageIds"
            )
        expected_categories = tuple(
            dict.fromkeys(item.category for item in self.inputs)
        )
        if self.categories != expected_categories:
            raise ValueError(
                "DashboardStepWakeTriggerView.categories must preserve the unique "
                "category order of inputs; "
                f"expected={expected_categories!r} actual={self.categories!r}"
            )
        if self.inputs and self.entry_state is not None:
            raise ValueError(
                "DashboardStepWakeTriggerView: external inputs cannot carry an "
                f"entry_state; actual={self.entry_state!r}"
            )
        if not self.inputs and self.entry_state is None:
            raise ValueError(
                "DashboardStepWakeTriggerView: empty inputs require entry_state"
            )
        return self


class DashboardStepNamespaceChangeCountsView(_StepView):
    """Per-class Variables/Functions/Handles this Step changed, recorded at
    commit (`StepExecutionRecord.namespace_change_counts`): the rows that class
    lists, added, changed and removed alike.

    Absence of this whole view on `DashboardRunStepView.namespace_change_counts`
    -- not a zero-valued instance -- is how a Step recorded before this fact
    existed is distinguished from a Step that changed nothing.
    """

    variables: Annotated[int, Field(ge=0)]
    functions: Annotated[int, Field(ge=0)]
    handles: Annotated[int, Field(ge=0)]


class DashboardRunStepView(_StepView):
    context_id: ContextId
    run_id: RunId
    step_seq: int
    step_id: StepId = Field(min_length=1)
    mode: StepMode = StepMode.NORMAL
    agent_summary: str | None = None
    status: str
    attempt: int = 1
    wake_trigger: DashboardStepWakeTriggerView | None = None
    tool_calls: tuple[DashboardToolCallView, ...] = ()
    # None for a Step committed before per-class namespace counts were
    # recorded -- a distinct fact from a Step that recorded zero for every
    # class, which carries a present view with all three fields at 0.
    namespace_change_counts: DashboardStepNamespaceChangeCountsView | None = None
    # Outcomes that outlived the Step and name no Tool invocation, so they
    # belong to the Step rather than to any one of its calls.
    unattributed_async_results: tuple[DashboardToolCallAsyncResultView, ...] = ()
    work_item_transitions: tuple[DashboardStepWorkItemTransitionView, ...] = ()
    error: str | None = None
    input_tokens: int = 0
    # The share of input_tokens the provider served from its prompt cache. A
    # recorded figure, not an estimate.
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    # Absent means the runtime could not measure it, which is not the same as
    # zero: a Step with no succeeded decision has no inference duration, and a
    # Step recorded before execution timing existed has no execution duration.
    inference_ms: int | None = None
    exec_ms: int | None = None
    # Host clock, taken when the Step's inference was requested. The Step
    # lifecycle instants below are derived from the Messages that admitted and
    # settled the Step, so only this one states when compute began.
    inference_started_at: float | None = None
    admitted_at: float
    settled_at: float | None = None


@unique
class DashboardStepResultStatus(StrEnum):
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    # A settled Step whose `return` was not taken: its block ran and the Agent
    # continues. Its stored terminal is failed.
    PARTIAL = "partial"
    # A Step the Host's stop interrupted before any of its code began: nothing
    # ran, and its Run continued with a fresh Step. Its stored terminal is
    # failed.
    INTERRUPTED = "interrupted"


class DashboardStepTextOutputView(_StepView):
    text: str
    total_characters: int = Field(ge=0)
    omitted_characters: int = Field(ge=0)


class DashboardRunStepDetailView(_StepView):
    decision_operation_id: OperationId | None = None
    status: DashboardStepResultStatus
    mode: StepMode = StepMode.NORMAL
    agent_summary: str | None = None
    canonical_code: str | None = None
    terminal_error: DashboardStepTerminalErrorView | None = None
    text_output: DashboardStepTextOutputView | None = None
    # Present only when a model decision completed; absent for non-LLM Steps
    # or Steps whose decision did not reach a terminal completion.
    finish_reason: str | None = None


class DashboardStepTerminalErrorView(_StepView):
    category: str
    summary: str
    location: str
    # How many lines of Agent code ran before this Step's own raise, the same
    # `executed_line_count` authority Code History's own entries carry
    # (kernel/task/observation_render.py). None when `location` names no Agent
    # code line, so no executed-line boundary is known to draw for this Step.
    executed_line_count: Annotated[int, Field(ge=0)] | None = None
    # Set when this Step's own model request is what failed.
    model_failure: DashboardModelFailureView | None = None
    # The code of the typed operation failure that ended this Step, when one did.
    failure_code: str | None = None


@unique
class DashboardStepContextAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@unique
class DashboardStepContextUnavailableReason(StrEnum):
    DECISION_NOT_REQUESTED = "decision_not_requested"
    AGENT_PROMPT_SNAPSHOT_NOT_RECORDED = "agent_prompt_snapshot_not_recorded"
    # Reachable only from a Job-scope read, which names no Step: the Step-scoped
    # endpoint names a `step_seq` and answers 404 when it is absent.
    NO_STEP_RECORDED = "no_step_recorded"


@unique
class DashboardStepNamespaceDiffUnavailableReason(StrEnum):
    RECORDED_BEFORE_OWN_OBSERVATION = "recorded_before_own_observation"
    NAMESPACE_GENERATION_NOT_PUBLISHED = "namespace_generation_not_published"


@unique
class DashboardPromptRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class DashboardReplayedCallView(_StepView):
    """One call an assistant message replayed: its id, name and code."""

    call_id: str
    name: str
    code: str


class DashboardProviderMessageView(_StepView):
    """One exact recorded Provider message, structure preserved.

    `content` is the same `str | tuple[JsonObject, ...]` shape recorded on
    `AgentProviderMessage`: Full Context renders the recorded block structure
    verbatim and never flattens a media-bearing message to text
    (`docs/ARCHITECTURE.md` Full Context rule). An assistant message carries the
    call its Step replayed, and a `tool` message the id of the call it answers.
    """

    role: DashboardPromptRole
    content: str | tuple[JsonObject, ...]
    tool_calls: tuple[DashboardReplayedCallView, ...]
    tool_call_id: str | None


class DashboardMailboxItemView(_StepView):
    """One exact recorded Agent-visible mailbox message."""

    index: int
    message: AgentVisibleMessage
    display_at: str


class DashboardStepWorkItemContextView(_StepView):
    """One Agent-visible Work item paired with its Dashboard-only identity.

    `work_item_id` is never sent to the Provider (the Agent addresses Work
    items by goal); it is captured only at Data Plane assembly time so a
    historical Step keeps its identity pairing even after the live Work
    item's goal is later revised.
    """

    work_item_id: WorkItemId
    goal: str
    done_when: tuple[str, ...] = ()
    phase: str
    active_wait: str | None

    @field_validator("done_when", mode="before")
    @classmethod
    def _decode_claim(cls, value: object) -> tuple[str, ...]:
        decoded = validate_claim(
            TypeAdapter(tuple[str, ...] | None).validate_python(value)
        )
        return decoded if decoded is not None else ()


class DashboardStepSkillContextView(_StepView):
    """One pinned Skill's full text paired with its owning Plugin.

    `plugin_name` is never sent to the Provider; captured at assembly time
    for the Dashboard's Skill-to-Plugin jump.
    """

    name: str
    content: str
    plugin_name: str


class DashboardStepInstructionFileView(_StepView):
    """One file a paths declaration read into the Agent's resident context,
    kept apart from the joined prompt text so the Dashboard can jump to the
    exact file it came from. AGENTS.md is one such declaration's
    files, not the only ones this view carries."""

    path: str
    text: str


class DashboardHandleContractView(_StepView):
    """What one observed Resource's Handle type declares about itself.

    Held once per `handle_type` rather than once per observation: a declaration
    is a fact about the type, so several Resources of one type share one entry
    and a reader joins an observation to it by `handle_type`.

    `methods` is the resolved set — protocol methods, custom methods and the
    universal state contract — so no reader re-derives it from `protocols`.
    `protocols` carries only the kinds; each protocol's kernel operation names
    are runtime routing, not something an operator reads.

    Unlike the `live_*` fields beside it, this is not recorded with the Step. It
    is resolved when the Step is read, from the Handle declarations the running
    instance holds.
    """

    handle_type: str
    description: str
    resource_type: str
    lifecycle_kind: HandleLifecycleKind
    identity_fields: tuple[str, ...]
    protocols: tuple[HandleProtocolKind, ...]
    methods: tuple[HandleMethodSpec, ...]
    tier: HandleDisclosureTier
    """DISCLOSURE-RULES-002's disclosure tier: whether every method above
    carries its signature in the Agent's resident prompt block (``RESIDENT``)
    or its name alone (``CHAIN``)."""


class DashboardPromptBlockSizeView(_StepView):
    """One prompt block's size, and how it moved since the previous Step.

    ``estimated_tokens`` is derived from the same (provider, model)
    characters-per-token ratio `kernel.execution.usage.characters_per_token_ratio`
    folds from recorded usage, then scaled so every block's
    ``estimated_tokens`` sums exactly to the Step's own recorded
    ``input_tokens`` (TOKEN-ATTRIBUTION-001). It is `None` -- never a zero --
    on a Step whose inference recorded no `input_tokens`, and it is always an
    estimate distinct from that one measured total, never a second
    measurement.
    """

    characters: int = Field(ge=0)
    character_delta: int
    estimated_tokens: int | None = Field(default=None, ge=0)


class DashboardPromptTurnView(_StepView):
    """One retained turn inside the control plane, by characters.

    Both figures are `len()` of a field the turn recorded on its own, so the
    joined history is never parsed to obtain them.

    `completion_characters` is `None` where the turn recorded no completion.
    It is zero for a tool-only completion, whose generation is its native call
    and carries no assistant text.
    """

    step_seq: StepSeq
    mailbox_characters: int = Field(ge=1)
    completion_characters: int | None = Field(ge=0)


class DashboardPromptCompositionView(_StepView):
    """What this Step's prompt was made of, by characters.

    The three blocks are exactly what `AgentPromptSnapshot` stores: the static
    instructions, the Data Plane, and the control plane (retained turns plus
    this Step's mailbox). Characters remain the primary unit -- they size the
    exact text without estimation. Each block's `DashboardPromptBlockSizeView`
    also carries `estimated_tokens`, an explicit estimate derived from the
    same ratio and normalized to the Step's one measured `input_tokens` total
    (TOKEN-ATTRIBUTION-001); it is never presented as a second measurement.

    The control plane is the one block with internal structure, and the three
    fields below state it: `retained_turns` in the order the snapshot holds
    them, this Step's own mailbox beside them, and what the joins between the
    pieces spend. `control_plane.characters` equals their sum exactly, so a bar
    drawn from the pieces fills the block it divides.

    This Step's mailbox is a peer of the turns and not a turn with no
    completion: it is the part with no answer in it yet, and it has no
    `AgentGenerationTurn`. Modelling it as one would make "this Step's inbox"
    and "a past Step that produced nothing" the same shape.

    All three are `None` together on a composition recorded before the
    breakdown existed — never taken, so the control plane reads as one block.
    A Step that genuinely retained no turns states `()` and its own mailbox as
    the whole block instead; only the second is a statement about the Task.
    """

    static_prompt: DashboardPromptBlockSizeView
    data_plane: DashboardPromptBlockSizeView
    control_plane: DashboardPromptBlockSizeView
    stable_prefix_characters: int | None = Field(default=None, ge=0)
    # The later boundary ending immediately after Code History. Both
    # fields share one absence
    # vocabulary rather than a third state:
    #   - `stable_prefix_characters is None`: this Step's snapshot predates
    #     the boundary policy (contract version below 10). Neither boundary
    #     exists, and this field is `None` too.
    #   - `stable_prefix_characters is not None and
    #     extended_prefix_characters is None`: the policy applies to this
    #     Step, but it has no Code History section, so there is no later
    #     boundary to draw.
    extended_prefix_characters: int | None = Field(default=None, ge=0)
    # The retained-tail boundary (PROMPT-TAIL-003): the end of the last
    # retained turn's final Provider message, immediately before the current
    # user message. The same absence vocabulary as `extended_prefix_characters`,
    # against the same `stable_prefix_characters is None` predates-the-policy
    # state:
    #   - `stable_prefix_characters is not None and
    #     retained_tail_characters is None`: the policy applies to this Step,
    #     but it retained no turn (Step 0, or a Step right after a jump), so
    #     there is no retained-tail boundary to draw.
    retained_tail_characters: int | None = Field(default=None, ge=0)
    retained_turns: tuple[DashboardPromptTurnView, ...] | None = None
    current_mailbox_characters: int | None = Field(default=None, ge=1)
    separator_characters: int | None = Field(default=None, ge=0)


class DashboardVariableMemoryView(_StepView):
    """What the sandbox reported about resident variable memory for this Step.

    The sandbox is the only side that measures live Python objects, so every
    figure here is the one it recorded; nothing is re-measured or re-derived at
    read time.

    `oversized_resident_bytes` is the per-variable threshold above which the
    Agent's own `[Variables]` section carries an externalize nudge; it bounds a
    single variable. Nothing bounds the namespace as a whole.

    A per-name share is deliberately absent: it is `estimated_bytes` over
    `total_bytes`, and whether one variable is oversized is a comparison
    against the threshold above. Both are the reader's arithmetic on figures
    already stated, and restating them here would be a second authority.
    """

    total_bytes: int = Field(ge=0)
    oversized_resident_bytes: int = Field(gt=0)


class DashboardCodeHistoryEntryView(_StepView):
    """One recorded Code History entry, projected exactly as
    `CodeHistoryState` recorded it: the Step it evicted, whether
    that Step completed or failed, its own intent line when one was recorded,
    and -- for a failed Step -- where it stopped, how far it ran, and why when
    the build that appended the entry recorded a reason. A Code History entry
    is frozen when it is appended, so nothing here is recomputed from live
    Step state.
    """

    step_id: StepId
    step_seq: int
    terminal_outcome: DashboardStepResultStatus
    intent_summary: str | None = None
    # None on a failed entry means no reason was ever recorded for it.
    failure_summary: str | None = None
    failure_location: str | None = None
    # How many of canonical_code's lines ran before the raise. None means the
    # failure location carried no line number and no boundary is drawn; 0
    # means the boundary is drawn above the first line.
    executed_line_count: Annotated[int, Field(ge=0)] | None = None
    canonical_code: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_terminal_payload(self) -> DashboardCodeHistoryEntryView:
        if self.terminal_outcome not in (
            DashboardStepResultStatus.COMPLETED,
            DashboardStepResultStatus.FAILED,
        ):
            raise ValueError(
                "DashboardCodeHistoryEntryView.terminal_outcome must be "
                f"completed or failed; actual={self.terminal_outcome!r}"
            )
        if self.terminal_outcome is DashboardStepResultStatus.COMPLETED:
            if (
                self.failure_summary is not None
                or self.failure_location is not None
                or self.executed_line_count is not None
            ):
                raise ValueError(
                    "DashboardCodeHistoryEntryView: a completed entry forbids "
                    "failure fields"
                )
            return self
        if self.failure_location is None:
            raise ValueError(
                "DashboardCodeHistoryEntryView: a failed entry requires "
                "failure_location"
            )
        return self


@unique
class DashboardStateSegmentForm(StrEnum):
    """The wire mirror of `perdura.kernel.execution.agent_prompt_segments
    .StateSegmentForm`, in the same spelling (PROMPT-TAIL-011). Contracts do
    not import Kernel, so this restates that module's closed vocabulary for
    the wire rather than sharing its type -- the same pattern
    `DashboardMilestoneKind` (`contracts/dashboard/jobs.py`) already follows
    for a Kernel-owned vocabulary.
    """

    FULL = "full"
    CHANGES = "changes"


@unique
class DashboardFullStateReason(StrEnum):
    """The wire mirror of `perdura.kernel.execution.agent_prompt_segments
    .FullStateReason`, in the same spelling (PROMPT-TAIL-011).

    The wire names the same reason the kernel selects.
    """

    NO_ANCHOR = "no_anchor"
    INTERRUPTED_NAMESPACE = "interrupted_namespace"


class DashboardStepFullContextView(_StepView):
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    step_seq: int
    availability: DashboardStepContextAvailability
    unavailable_reason: DashboardStepContextUnavailableReason | None
    operation_id: OperationId | None
    operation_phase: OperationPhase | None
    operation_outcome: OperationOutcome | None
    model_id: ModelId | None
    parser_version: str | None
    data_plane_sections: tuple[AgentDataPlaneSection, ...] | None
    capability_instruction: str | None = None
    capabilities: tuple[AgentCapability, ...] | None = None
    # Context-relative configured Memory root for resolving recorded Index links.
    # A request without a Memory Index may have no configured Memory provider.
    memory_root: str | None
    full_context: tuple[DashboardProviderMessageView, ...]
    # `None` when no prompt snapshot was recorded for this Step, which is the
    # same condition that leaves `data_plane_sections` absent.
    prompt_composition: DashboardPromptCompositionView | None = None
    variables_diff: DashboardNamespaceCategoryDiffView | None = None
    handles_diff: DashboardHandleDiffView | None = None
    namespace_diff_unavailable_reason: (
        DashboardStepNamespaceDiffUnavailableReason | None
    ) = None
    # Structured projections of facts already persisted alongside this exact
    # snapshot. `None` only for decisions recorded before
    # the backing snapshot field existed; no live or flattened fallback exists.
    mailbox_items: tuple[DashboardMailboxItemView, ...] | None = None
    live_functions: tuple[AgentDataPlaneFunction, ...] | None = None
    live_handles: tuple[AgentDataPlaneHandleObservation, ...] | None = None
    live_variables: tuple[AgentDataPlaneVariable, ...] | None = None
    # The capacity the variables above were held against. Absent on exactly the
    # condition that leaves `live_variables` absent: both come from the one
    # recorded namespace observation.
    variable_memory: DashboardVariableMemoryView | None = None
    variable_attribution: tuple[DashboardVariableAttributionView, ...] | None = None
    # Resolved when this Step is read, not recorded with it: the declaration of
    # every Handle type observed above that the running instance still holds.
    handle_contracts: tuple[DashboardHandleContractView, ...] | None = None
    # Dashboard-only companion facts captured at assembly time.
    # `None` only for decisions recorded before dashboard_assembly capture
    # existed, or a context-compaction Step (no companion is computed for
    # those); the Dashboard exposes no jump/identity chips for those Steps,
    # never a live/reconstructed value.
    work_items: tuple[DashboardStepWorkItemContextView, ...] | None = None
    skills: tuple[DashboardStepSkillContextView, ...] | None = None
    instructions: tuple[DashboardStepInstructionFileView, ...] | None = None
    # The recorded Code History for this Step's snapshot, as entries rather
    # than the flattened prompt text. `None` under the same
    # condition that leaves work_items/skills/instructions `None`.
    code_history_entries: tuple[DashboardCodeHistoryEntryView, ...] | None = None
    # The recorded compaction cursor alone, without the text it bounds; `None`
    # both when no dashboard_assembly was captured and when nothing has been
    # compacted yet, exactly as `DashboardTaskNamespaceView`'s field of the
    # same name reads the one accessor for the same recorded cursor.
    code_history_compacted_until_step_seq: int | None = None
    # This Step's recorded state segment form (PROMPT-TAIL-011), read straight
    # from `AgentPromptSnapshot.current_state.form` -- never derived by
    # parsing the `[State @ Step N]` / `[State Changes @ Step N]` heading
    # text. `None` exactly when no snapshot has a state segment to describe:
    # a snapshot recorded before the Data Plane split into
    # `context_prefix`/`current_state` (`current_state is None`), or one whose
    # `current_state` carries no sections and whose form is FULL (Step 0
    # before the split, or a Compaction Step) -- a CHANGES form renders its
    # heading, and therefore has a `state_form`, even with no sections
    # (APPEND-009: an idle Step still names its own place in the chain).
    #
    # Names no anchor Step (APPEND-009): a CHANGES form is always relative to
    # the Step immediately before it, so a recorded base index would always
    # be N-1. `CurrentState.anchor_step_index`, this field's former source,
    # is deleted for the same reason.
    state_form: DashboardStateSegmentForm | None = None
    # Set exactly when `state_form` is FULL and the recorded snapshot carried
    # a reason (every snapshot recorded under contract 15 or later); `None`
    # on a FULL segment recorded before this contract, which recorded none.
    state_full_reason: DashboardFullStateReason | None = None

    @model_validator(mode="after")
    def _validate_state_form(self) -> DashboardStepFullContextView:
        if self.state_form is DashboardStateSegmentForm.CHANGES:
            if self.state_full_reason is not None:
                raise ValueError(
                    "DashboardStepFullContextView: a CHANGES state_form must not "
                    "carry state_full_reason"
                )
        elif self.state_form is None and self.state_full_reason is not None:
            raise ValueError(
                "DashboardStepFullContextView: state_full_reason requires state_form"
            )
        return self

    @model_validator(mode="after")
    def _validate_availability(self) -> DashboardStepFullContextView:
        if self.availability is DashboardStepContextAvailability.AVAILABLE:
            if self.unavailable_reason is not None:
                raise ValueError(
                    "DashboardStepFullContextView: available context cannot have an "
                    f"unavailable_reason; actual={self.unavailable_reason!r}"
                )
            if self.operation_id is None or self.operation_phase is None:
                raise ValueError(
                    "DashboardStepFullContextView: available context requires one "
                    "operation identity and phase"
                )
            if not self.data_plane_sections:
                raise ValueError(
                    "DashboardStepFullContextView: available context requires exact "
                    "recorded Data Plane sections"
                )
            if self.memory_root is None and any(
                section.kind is AgentDataPlaneSectionKind.MEMORY_INDEX
                for section in self.data_plane_sections
            ):
                raise ValueError(
                    "DashboardStepFullContextView: available context requires the "
                    "root the Memory Index section resolves links against"
                )
            if not self.full_context:
                raise ValueError(
                    "DashboardStepFullContextView: available context requires exact "
                    "recorded Provider messages"
                )
            if self.namespace_diff_unavailable_reason is None:
                if self.variables_diff is None or self.handles_diff is None:
                    raise ValueError(
                        "DashboardStepFullContextView: available context requires "
                        "variables_diff and handles_diff when own observation is "
                        "available"
                    )
            elif self.variables_diff is not None or self.handles_diff is not None:
                raise ValueError(
                    "DashboardStepFullContextView: unavailable namespace diff cannot "
                    "carry variables_diff or handles_diff"
                )
            if (self.live_handles is None) != (self.handle_contracts is None):
                raise ValueError(
                    "DashboardStepFullContextView: handle_contracts accompanies "
                    "live_handles exactly, because it is the join over it; "
                    f"live_handles_recorded={self.live_handles is not None!r} "
                    f"handle_contracts_resolved={self.handle_contracts is not None!r}"
                )
            if self.handle_contracts is None or self.live_handles is None:
                return self
            declared = tuple(contract.handle_type for contract in self.handle_contracts)
            if len(set(declared)) != len(declared):
                raise ValueError(
                    "DashboardStepFullContextView: one declaration per Handle type; "
                    f"handle_types={declared!r}"
                )
            observed = {handle.handle_type for handle in self.live_handles}
            orphaned = tuple(sorted(set(declared) - observed))
            if orphaned:
                raise ValueError(
                    "DashboardStepFullContextView: a declaration whose Handle type "
                    "no Resource observed cannot be carried; "
                    f"orphaned_handle_types={orphaned!r} "
                    f"observed_handle_types={tuple(sorted(observed))!r}"
                )
            return self
        if self.unavailable_reason is None:
            raise ValueError(
                "DashboardStepFullContextView: unavailable context requires a reason"
            )
        if (self.operation_id is None) != (self.operation_phase is None):
            raise ValueError(
                "DashboardStepFullContextView: operation identity and phase must be "
                "both present or both absent"
            )
        if (
            self.data_plane_sections is not None
            or self.memory_root is not None
            or self.full_context
            or self.variables_diff is not None
            or self.handles_diff is not None
            or self.namespace_diff_unavailable_reason is not None
            or self.mailbox_items is not None
            or self.live_functions is not None
            or self.live_handles is not None
            or self.handle_contracts is not None
            or self.live_variables is not None
            or self.work_items is not None
            or self.skills is not None
            or self.instructions is not None
            or self.code_history_entries is not None
            or self.code_history_compacted_until_step_seq is not None
            or self.state_form is not None
            or self.state_full_reason is not None
        ):
            raise ValueError(
                "DashboardStepFullContextView: unavailable context cannot expose "
                "snapshot-derived panels"
            )
        return self


class DashboardStepFileChangesView(_StepView):
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    changes: tuple[CapturedFileChange, ...]


class DashboardVariableStepRefView(_StepView):
    """One Step named by identity, ordinal, and start -- the shape a variable
    provenance fact points at, so a reader never has to make a second lookup
    to say when the Step it names ran."""

    step_id: StepId
    step_seq: int = Field(ge=0)
    step_started_at: float


class DashboardVariableAttributionView(_StepView):
    """One Run variable's reverse-indexed causal history (#16): the Step that
    wrote it, when, every Step that read it, and how long it has stayed in
    scope.

    Built by folding the same forward facts `variables_diff` and
    `AgentDataPlaneNamespaceObservation.read_public_paths` already carry per
    recorded Step into a lookup keyed by `public_path`; this is a reverse
    index over those facts, not a second variable-fact authority.
    """

    public_path: str
    # None only when this name's creation predates the Run's earliest
    # decodable namespace snapshot -- a recorded-history limit, not an
    # unknown value the Run itself failed to record.
    created: DashboardVariableStepRefView | None = None
    # None when no write to this name was observed in recorded history.
    last_written: DashboardVariableStepRefView | None = None
    write_step_count: int = Field(default=0, ge=0)
    # Present exactly while this name is deleted as of the newest recorded
    # Step; a variable presently in scope carries None.
    removed: DashboardVariableStepRefView | None = None
    # Every Step, oldest first, whose recorded read-tracking observed this
    # name subscripted (`ns[name]`) from the live namespace. Read access
    # bypassing `__getitem__` at the CPython C layer (`dict.get`, `in`) is not
    # observable and is not represented here (see bootstrap.py
    # TaskExecutionNamespace docstring).
    read_steps: tuple[DashboardVariableStepRefView, ...] = ()

    @model_validator(mode="after")
    def _validate_shape(self) -> DashboardVariableAttributionView:
        if self.write_step_count == 0 and self.last_written is not None:
            raise ValueError(
                "DashboardVariableAttributionView: last_written requires at "
                f"least one recorded write; public_path={self.public_path!r} "
                f"write_step_count={self.write_step_count}"
            )
        if self.write_step_count > 0 and self.last_written is None:
            raise ValueError(
                "DashboardVariableAttributionView: a recorded write requires "
                f"last_written; public_path={self.public_path!r} "
                f"write_step_count={self.write_step_count}"
            )
        indexes = tuple(step.step_seq for step in self.read_steps)
        if indexes != tuple(sorted(set(indexes))):
            raise ValueError(
                "DashboardVariableAttributionView.read_steps must be strictly "
                f"increasing by step_seq; public_path={self.public_path!r} "
                f"indexes={indexes!r}"
            )
        return self

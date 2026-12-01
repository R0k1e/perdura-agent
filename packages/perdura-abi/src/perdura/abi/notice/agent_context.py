"""Immutable declarative and visible inputs for one agent context."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Self

from perdura.abi.context import ContextGoalStatus
from perdura.abi.context_observation import ContextSubscriptionObservation
from perdura.abi.deferred_model import DeferredBoundaryModel
from perdura.abi.execution.reference_input import StepReferenceInput
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.temporal import resolve_timezone
from perdura.abi.tool.specification import (
    HandleLifecycleKind,
    HandleStateResult,
)
from perdura.abi.tool.taught_passage import TaughtPassage
from perdura.primitive.identities import ContextId, StepId, StepSeq
from pydantic import (
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)


def _require_tuple(value: object, *, location: str) -> object:
    if not isinstance(value, tuple):
        raise ValueError(
            f"{location}: expected an ordered tuple; actual_type={type(value).__name__}"
        )
    return value


class AgentCapabilityMemberKind(StrEnum):
    """Closed kinds nested beneath one effective capability identity.

    - ``HANDLE``: a module-reachable concrete Handle-type pointer; carries
      only the Handle's own type name, never a signature.
    - ``TOOL``: one callable a module owns, named unconditionally.
    - ``METHOD``: one method a ``HandleSpec`` declares -- its own custom
      method or one a composed Protocol supplies -- named unconditionally on
      that Handle's own capability (``HANDLE-METHOD-NAMING-001``).
    - ``ATTRIBUTE``: a pure Handle-producing property, carrying property syntax
      and its concrete target without callable parentheses.
    - ``SHAPE``: one return shape defined once beside the handle that uses
      it. ``signature`` is the definition text, not a call.
    """

    HANDLE = "handle"
    TOOL = "tool"
    ATTRIBUTE = "attribute"
    METHOD = "method"
    SHAPE = "shape"


class AgentCapabilityMember(DeferredBoundaryModel):
    """One bounded child identity in the resident capability catalog.

    ``signature`` is the complete callable syntax of a ``TOOL`` or
    ``METHOD``, kept for ``man()``, the info index's structured rows and the
    Dashboard. ``catalog_signed`` states that the static catalog prints that
    signature and ``description`` beneath the name, as the Tool's tier
    (``documentation_snapshot.tool_is_signed``) or the Handle's
    ``HandleSpec.catalog_signed_methods`` declares; ``description`` is
    present exactly then. A ``SHAPE`` member carries only ``signature``, the
    definition written once.

    ``shared_with`` names the Handle type this member's Handle declares in
    ``HandleSpec.contract_shared_with`` when that type has a method of the
    same name. The folded catalog then lists the method by reference to that
    type rather than by name; the member keeps its own signature for
    ``man()``.

    ``members`` is non-empty only on a ``HANDLE`` member, and holds only the
    ``METHOD``, ``ATTRIBUTE`` and ``SHAPE`` members that belong to that Handle type, so a
    rendered method sits under its receiver.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AgentCapabilityMemberKind
    name: str = Field(min_length=1)
    signature: str | None = None
    description: str | None = None
    shared_with: str | None = None
    catalog_signed: bool = False
    members: tuple[AgentCapabilityMember, ...] = ()

    @model_validator(mode="after")
    def _only_a_handle_nests_methods_and_shapes(self) -> Self:
        if self.catalog_signed and (
            self.kind
            not in (AgentCapabilityMemberKind.TOOL, AgentCapabilityMemberKind.METHOD)
            or self.signature is None
        ):
            raise ValueError(
                f"AgentCapabilityMember[{self.name}]: only a signed tool or "
                f"method may be printed with its signature; "
                f"kind={self.kind.value!r}"
            )
        if not self.members:
            return self
        if self.kind is not AgentCapabilityMemberKind.HANDLE:
            raise ValueError(
                f"AgentCapabilityMember[{self.name}]: only a handle member may "
                f"nest members; kind={self.kind.value!r}"
            )
        nested_kinds = {
            AgentCapabilityMemberKind.ATTRIBUTE,
            AgentCapabilityMemberKind.METHOD,
            AgentCapabilityMemberKind.SHAPE,
        }
        for member in self.members:
            if member.kind not in nested_kinds:
                raise ValueError(
                    f"AgentCapabilityMember[{self.name}]: a handle may nest only "
                    f"method, attribute and shape members; {member.name!r} is "
                    f"{member.kind.value!r}"
                )
        return self


class AgentCapability(DeferredBoundaryModel):
    """One compact effective capability identity for system-prompt bootstrap.

    ``signature`` is populated for a directly-callable capability (a bare
    top-level Tool, ``kind="primitive"``) whose contract declares
    ``tier=ToolTier.SIGNED``; a returned Shape in it is written inline as
    ``{"key": type, ...}``. Every other kind leaves it ``None``.
    The capability kinds are ``module``, ``handle``, ``binding``, and
    ``primitive``. A ``binding`` names a me receiver and points to its module.
    There is no ``kind="protocol"`` capability
    (``DISCLOSURE-RULES-003``). ``protocols``
    names one Handle's effective Protocol composition (``kind="handle"``
    capabilities only) for the Dashboard projection and for ``man()`` -- it
    is a statement about that Handle, not the path by which a Protocol
    method's name or signature reaches the Agent: every method a composed
    Protocol supplies is instead a named ``METHOD`` member of that same
    Handle capability's own ``members`` (``HANDLE-METHOD-NAMING-001``).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str
    state: str | None = None
    signature: str | None = None
    protocols: tuple[str, ...] = ()
    members: tuple[AgentCapabilityMember, ...] = ()
    parent: str | None = None
    """The full name of the module this capability renders under (CAP-005).

    Populated only for ``kind="module"`` capabilities; a root module (one the
    documentation tree gives no ``parent_full_name``) carries ``None``. This is
    the structural fact the rendered block's indentation states visually and
    the Dashboard projection needs explicitly, since it cannot infer nesting
    from a dotted name it may not receive."""


class AgentDefinition(DeferredBoundaryModel):
    """Validated base instructions and one rendered static tool prompt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_instructions: tuple[str, ...]
    capability_instruction: str = ""
    capabilities: tuple[AgentCapability, ...] = ()
    # CAP-004: the declared module order this prompt's own file states, read
    # by `task_supervision_projection.load_job_agent_definition` and passed
    # through to `project_callable_capabilities` at
    # `project_agent_definition`. Carried here (rather than only as a loose
    # argument) so a caller that already holds one `AgentDefinition` -- the
    # loaded prompt file -- has the order beside the instructions it came
    # from. Empty reproduces the alphabetical, flat module ordering the
    # projection produces with no order given.
    module_order: tuple[str, ...] = ()
    # Passages of `base_instructions` that teach one tool module, carried
    # beside the instructions for the same reason `module_order` is:
    # `project_agent_definition` drops those whose module the run withdrew.
    taught_passages: tuple[TaughtPassage, ...] = ()

    @field_validator(
        "base_instructions",
        "capabilities",
        "module_order",
        "taught_passages",
        mode="before",
    )
    @classmethod
    def _require_ordered_tuples(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return _require_tuple(
            value,
            location=f"AgentDefinition.{info.field_name or 'ordered_field'}",
        )

    @field_validator("capability_instruction")
    @classmethod
    def _validate_capability_instruction(cls, value: str) -> str:
        if value and not value.strip():
            raise ValueError("AgentDefinition.capability_instruction cannot be blank")
        return value

    @field_validator("base_instructions")
    @classmethod
    def _validate_instructions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for index, instruction in enumerate(value):
            if not instruction.strip():
                raise ValueError(
                    "AgentDefinition.base_instructions: blank instruction entry; "
                    f"index={index} value={instruction!r}"
                )
        return value


class AgentDataPlaneContext(DeferredBoundaryModel):
    """Canonical Job identity visible to the current Agent Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    goal: str
    arguments_excerpt: str | None = None
    # The declared return contract as text, or None when none is declared.
    return_shape_excerpt: str | None = None
    goal_status: ContextGoalStatus = ContextGoalStatus.PENDING
    reference_inputs: tuple[StepReferenceInput, ...] = ()


class AgentDataPlaneFilesystem(DeferredBoundaryModel):
    """The filesystem capabilities bound on ``me`` for this Step.

    The fields hold the Host capability roots the sandbox binds as ``Path``
    values. The Agent-visible ``[Me]`` section names each root as an excerpt
    assignment rather than printing those Host absolute strings.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    workdir: str = ""
    shared: str = ""
    user_root: str = ""


class TimezonePolicy(DeferredBoundaryModel):
    """Effective user timezone policy for one Agent Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_timezone: str | None = None

    @field_validator("user_timezone")
    @classmethod
    def _validate_user_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        resolve_timezone(normalized)
        return normalized


class AgentDataPlaneSkill(DeferredBoundaryModel):
    """One complete ACTIVE SKILL.md pinned to the current Task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    content: str
    source: str = "SKILL.md"


class AgentDataPlaneFunction(DeferredBoundaryModel):
    """One public function observed from the Task namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    signature: str
    documentation_summary: str
    is_coroutine: bool
    created_step_id: StepId
    last_modified_step_id: StepId


class AgentDataPlaneHandleOperation(DeferredBoundaryModel):
    """What the Job records of the Operation one observed Handle names.

    ``outcome`` is absent while the Operation has not ended. ``elapsed_seconds``
    runs from the request to the observing Step's start while it runs and to
    the ending once it ended. ``deadline_seconds`` is the budget the request
    declared, absent when it declared none. ``read`` is whether the observing
    Task has a recorded read of the result that returned the ending.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: OperationOutcome | None = None
    elapsed_seconds: int = Field(ge=0)
    deadline_seconds: int | None = Field(default=None, gt=0)
    read: bool = False


class AgentDataPlaneHandleObservation(DeferredBoundaryModel):
    """Frozen cross-process observation of one public sandbox Handle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    handle_type: str
    lifecycle_kind: HandleLifecycleKind
    state: HandleStateResult
    # Absent on a Handle whose identity names no recorded Operation and on
    # the sandbox observation before Host resolution.
    operation: AgentDataPlaneHandleOperation | None = None


@unique
class CheckpointOmissionKind(StrEnum):
    """Why the last namespace checkpoint could not hold a Variable's value.

    - ``BUFFER_OVER_OBJECT_LIMIT``: one buffer the value reaches is larger
      than the sandbox's file-size limit, the largest object a checkpoint
      can hand over.
    - ``UNSERIALIZABLE``: the value, or something it reaches, cannot be
      pickled -- an open file, a socket, a generator, a lock, some C
      extension objects.
    """

    BUFFER_OVER_OBJECT_LIMIT = "buffer_over_object_limit"
    UNSERIALIZABLE = "unserializable"


class AgentDataPlaneBufferOverLimitOmission(DeferredBoundaryModel):
    """A Variable the last checkpoint omitted for a buffer over the object limit.

    The value is lost if the Task's residency is replaced.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT]
    buffer_bytes: int = Field(ge=1)
    limit_bytes: int = Field(ge=0)


class AgentDataPlaneUnserializableOmission(DeferredBoundaryModel):
    """A Variable the last checkpoint omitted because it cannot be pickled.

    ``error`` is the pickler's exception, ``<type>: <message>``, clipped to
    one bounded line. The value is lost if the Task's residency is replaced.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[CheckpointOmissionKind.UNSERIALIZABLE]
    error: str = Field(min_length=1)


# A Variable whose value the last namespace checkpoint could not hold: the
# checkpoint omitted its top-level name and saved every other name.
AgentDataPlaneCheckpointOmission = Annotated[
    AgentDataPlaneBufferOverLimitOmission | AgentDataPlaneUnserializableOmission,
    Field(discriminator="kind"),
]


class AgentDataPlaneVariable(DeferredBoundaryModel):
    """One bounded public non-handle value observed from the Task namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str
    value_type: str
    bounded_value_excerpt: str
    estimated_bytes: int = Field(ge=0)
    # A digest of the whole value, for telling whether it changed where its
    # bounded excerpt cannot. Compared, and never rendered into the prompt.
    # `None` on a Variable this field was not recorded for.
    value_fingerprint: str | None = None
    # The Step whose namespace access last recorded an assignment to this
    # name or an access to a mutable value under it -- the same two
    # conditions the sandbox already marks memory-dirty on
    # (TaskExecutionNamespace._record_variable_write,
    # TaskExecutionNamespace.__getitem__), stamped from the live StepId
    # rather than from `_var_step`, which also advances on an ordinary read
    # of an immutable value and so cannot serve as a change stamp. `None` on
    # a name this run has not yet stamped (PROMPT-TAIL-008).
    last_changed_step_id: StepId | None = None
    # Set when the last namespace checkpoint omitted this name; `None` when it
    # was checkpointed or no checkpoint has been taken.
    checkpoint_omission: AgentDataPlaneCheckpointOmission | None = None


class AgentDataPlaneSectionKind(StrEnum):
    """The semantic sections the runtime itself owns.

    Closed, because the runtime owns every member: a typo in a built-in kind
    must not silently render as an unknown section, and `memory_index` carries
    link resolution the Dashboard draws for it by name. A declared data-plane
    surface may contribute a kind outside this set — see
    `AgentDataPlaneSectionKindValue`.

    Runtime section producers declare these names. A Plugin contribution
    supplies its own name through `AgentDataPlaneSectionKindValue`; it does
    not add a member to the runtime's closed enum.
    """

    CONTEXT = "context"
    INSTRUCTIONS = "instructions"
    SUBSCRIPTIONS = "subscriptions"
    MEMORY_INDEX = "memory_index"
    COMPACTED_TRANSCRIPT = "compacted_transcript"
    CODE_HISTORY = "code_history"
    FUNCTIONS = "functions"
    HANDLES = "handles"
    VARIABLES = "variables"
    # What a restore before a Step that is no invocation boundary lost, fell
    # back from or replaced; emitted on that one Step only.
    NAMESPACE_RECOVERY = "namespace_recovery"
    # The runtime notice of an invocation boundary: the first Step a Run
    # admits, or the first a Run admits after another Run's Step became the
    # head of the Context's conversation. It states the trigger, the caller's
    # contract, a model change and that Step's namespace recovery facts.
    INVOCATION = "invocation"
    # The index a CHANGES-form state segment carries ahead of what changed:
    # every current public name across Functions, Handles, Variables
    # and the Memory Index, with no value excerpt (PROMPT-TAIL-007).
    # Never produced by a FULL segment.
    INDEX = "index"


type AgentDataPlaneSectionKindValue = AgentDataPlaneSectionKind | str
"""A built-in kind, or the open name a declared contribution chose.

Persisted inside `AgentPromptSnapshot.data_plane_sections`, so a current Step's
declared Plugin section remains readable after that Plugin is removed.
"""

_BUILTIN_SECTION_KIND_VALUES: frozenset[str] = frozenset(
    kind.value for kind in AgentDataPlaneSectionKind
)


def normalize_data_plane_section_kind(value: object) -> object:
    """Resolve a built-in kind to its enum member, leaving open names as text.

    The sole authority for that choice: without it a smart union may keep
    `"context"` as `str`, and one kind would have two in-memory identities.
    """

    if isinstance(value, AgentDataPlaneSectionKind):
        return value
    if isinstance(value, str) and value in _BUILTIN_SECTION_KIND_VALUES:
        return AgentDataPlaneSectionKind(value)
    return value


class SectionPlacement(StrEnum):
    """Which of the prompt's two Data Plane segments a section travels in.

    The criterion is whether the section's body changes with the Step. A
    definition section is byte-identical across the Steps of one Task, so it
    rides with the oldest retained turn and stays inside the cached leading
    text; a state section is re-derived every Step, so it rides with the
    current mailbox, immediately before the Step it describes.
    """

    DEFINITION = "definition"
    STATE = "state"


class AgentDataPlaneSection(DeferredBoundaryModel):
    """One ordered semantic section rendered for Provider and Dashboard.

    Identity within one Step is position in the ordered section tuple, not
    `kind`: a kind states what a section is, and two declarations may both
    contribute one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AgentDataPlaneSectionKindValue = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    placement: SectionPlacement

    @field_validator("kind", mode="before")
    @classmethod
    def _prefer_builtin_kind(cls, value: object) -> object:
        return normalize_data_plane_section_kind(value)


def data_plane_sections_at(
    sections: tuple[AgentDataPlaneSection, ...],
    placement: SectionPlacement,
) -> tuple[AgentDataPlaneSection, ...]:
    """Select one segment of an ordered section tuple, in its own order.

    The sole selector, kept beside the field it reads: the Provider renderer
    and the cache projection both take a segment from here, so neither
    re-derives one from section kinds and the two cannot disagree about where
    a section went.
    """

    return tuple(section for section in sections if section.placement is placement)


class AgentDataPlaneNamespaceObservation(DeferredBoundaryModel):
    """One exact observation from the live TaskExecutionNamespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    functions: tuple[AgentDataPlaneFunction, ...]
    handles: tuple[AgentDataPlaneHandleObservation, ...]
    variables: tuple[AgentDataPlaneVariable, ...]
    variable_memory_total_bytes: int = Field(ge=0)
    # Every public variable name the sandbox observed subscripted
    # (`ns[name]`) out of the live namespace since the previous flush,
    # deduplicated. `()` when nothing was read. Read access that bypasses
    # `__getitem__` at the
    # CPython C layer (`dict.get`, `in`) is not observable and is not
    # represented here (TaskExecutionNamespace docstring).
    read_public_paths: tuple[str, ...] = ()
    # Every public name bound to a list, tuple, or dict whose direct
    # elements/values are *all* themselves a Handle, stamped once at
    # observation time from the live value (`is_handle_value` -- a
    # structural, type-level fact, not a lifecycle one).
    # `render_handles_section` reads this to skip
    # per-element `[Handles]` rows for such a container: `[Variables]`'s own
    # `len=N handles types={...}` aggregate already states the same content
    # once, and this display-only convergence never removes an entry from
    # `handles` itself -- disclosure and recovery keep reading that
    # unchanged, complete field. An empty set also serves bounded Step
    # observations, which carry no container aggregation metadata and render
    # every Handle individually.
    flat_handle_container_public_paths: frozenset[str] = frozenset()

    @field_validator(
        "functions", "handles", "variables", "read_public_paths", mode="before"
    )
    @classmethod
    def _require_ordered_observations(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        normalized = tuple(value) if isinstance(value, list) else value
        return _require_tuple(
            normalized,
            location=f"AgentDataPlaneNamespaceObservation.{info.field_name or 'row'}",
        )


class AgentDataPlaneLostValueGraph(DeferredBoundaryModel):
    """Historical bounded namespace observation after value-graph loss."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    observation: AgentDataPlaneNamespaceObservation
    reason: str = Field(min_length=1)


class AgentHandleRecoveryOutcome(StrEnum):
    """The closed set of things a runtime replacement can do to one Handle.

    - ``RECONCILED``: the name is bound and its fields came from the kernel.
    - ``UNRECONCILED``: the name is bound, but its object could not be
      reconciled; the Handle's own states say what is left of it, and the
      entry's detail says why.
    - ``DROPPED``: the name is no longer bound at all.
    """

    RECONCILED = "reconciled"
    UNRECONCILED = "unreconciled"
    DROPPED = "dropped"


class AgentDataPlaneHandleRecovery(DeferredBoundaryModel):
    """What happened to one public Handle name across a runtime replacement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_path: str = Field(min_length=1)
    handle_type: str = Field(min_length=1)
    outcome: AgentHandleRecoveryOutcome
    detail: str = Field(min_length=1)


class AgentInterruptedCallOutcome(StrEnum):
    """How the Host recorded one call of an interrupted Step."""

    SUCCEEDED = "succeeded"
    OUTCOME_UNKNOWN = "outcome unknown"
    FAILED = "failed"
    NOT_STARTED = "not started"


class AgentInterruptedCall(DeferredBoundaryModel):
    """One call the interrupted Step issued: its compact label and outcome.

    ``call`` is the bounded, masked ``tool(key=value)`` label the call's
    outcome-unknown sentence uses, so the two name a call identically.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    call: str = Field(min_length=1)
    outcome: AgentInterruptedCallOutcome


class AgentNamespaceUnrestoredReason(StrEnum):
    """Why a first Step starts with an empty namespace though one was expected.

    - ``NO_READABLE_GENERATION``: no retained generation validated on disk.
    - ``RESTORE_REFUSED``: a generation was read but the sandbox could not
      load it, for example because a class it holds no longer imports.
    """

    NO_READABLE_GENERATION = "no_readable_generation"
    RESTORE_REFUSED = "restore_refused"


class AgentDataPlaneNamespaceRecovery(DeferredBoundaryModel):
    """The single report of what the Agent lost across a runtime replacement.

    ``expected_step_terminal_message_id`` names the Context's namespace head
    the restore aimed at; ``source_step_terminal_message_id`` names the
    generation actually restored, which differs from it after a fallback and
    is absent when nothing was restored. ``omitted_names`` are the names the
    restored generation's checkpoint omitted (each Variable's
    ``checkpoint_omission``): the generation holds every other name, and
    none of these is bound after the restore.
    ``interrupted_step_unsaved`` is set when the newest terminal Step was a
    process replacement and its generation is not the namespace head, so that
    Step's memory changes were not retained. It is a reported fact on its
    own: an exact restore of an older head, and a first Step with no saved
    generation, both carry it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    expected_step_terminal_message_id: str | None = Field(default=None, min_length=1)
    source_step_terminal_message_id: str | None = Field(default=None, min_length=1)
    expected_step_index: StepSeq | None = None
    source_step_index: StepSeq | None = None
    unrestored: AgentNamespaceUnrestoredReason | None = None
    environment_replaced: bool = False
    lost_value_graph: AgentDataPlaneLostValueGraph | None = None
    omitted_names: tuple[str, ...] = ()
    handles: tuple[AgentDataPlaneHandleRecovery, ...] = ()
    interrupted_step_unsaved: bool = False
    interrupted_calls: tuple[AgentInterruptedCall, ...] = ()

    @field_validator("handles", mode="before")
    @classmethod
    def _require_ordered_handles(cls, value: object) -> object:
        normalized = tuple(value) if isinstance(value, list) else value
        return _require_tuple(
            normalized,
            location="AgentDataPlaneNamespaceRecovery.handles",
        )

    @field_validator("omitted_names", mode="before")
    @classmethod
    def _require_ordered_omitted_names(cls, value: object) -> object:
        normalized = tuple(value) if isinstance(value, list) else value
        return _require_tuple(
            normalized,
            location="AgentDataPlaneNamespaceRecovery.omitted_names",
        )

    @model_validator(mode="after")
    def _require_reported_loss(self) -> Self:
        restored = self.source_step_terminal_message_id is not None
        expected = self.expected_step_terminal_message_id is not None
        if (restored and self.unrestored is not None) or (
            expected and not restored and self.unrestored is None
        ):
            raise ValueError(
                "AgentDataPlaneNamespaceRecovery names either the restored "
                "generation or why the expected one was not restored; "
                f"expected_step_terminal_message_id="
                f"{self.expected_step_terminal_message_id!r} "
                f"source_step_terminal_message_id="
                f"{self.source_step_terminal_message_id!r} "
                f"unrestored={self.unrestored!r}"
            )
        if not expected and (restored or self.unrestored is not None):
            raise ValueError(
                "AgentDataPlaneNamespaceRecovery restores only an expected "
                "namespace head"
            )
        if self.omitted_names and not restored:
            raise ValueError(
                "AgentDataPlaneNamespaceRecovery names omitted names only of a "
                f"restored generation; omitted_names={self.omitted_names!r}"
            )
        fell_back = (
            self.source_step_terminal_message_id is not None
            and self.source_step_terminal_message_id
            != self.expected_step_terminal_message_id
        )
        if (
            self.unrestored is None
            and not fell_back
            and not self.environment_replaced
            and self.lost_value_graph is None
            and not self.omitted_names
            and not self.handles
            and not self.interrupted_step_unsaved
        ):
            raise ValueError(
                "AgentDataPlaneNamespaceRecovery reports nothing; "
                "source_step_terminal_message_id="
                f"{self.source_step_terminal_message_id!r}: build this report only "
                "when something across the restore was lost or replaced"
            )
        return self


class AgentDataPlaneContribution(DeferredBoundaryModel):
    """One resolved block of resident content a declared surface produced.

    Carries its own kind and title because the host holds no branch per
    contributor: what a contribution renders as is stated by its declaration,
    not by the field it happens to arrive in.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AgentDataPlaneSectionKindValue = Field(min_length=1)
    title: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    body: str = Field(min_length=1)
    source: str = "declared-provider"
    scope: str = "task"
    # Carried from the contributor's own declaration, not decided here: what
    # a contribution renders as is stated by its declaration, and so is which
    # segment it renders in.
    placement: SectionPlacement = SectionPlacement.DEFINITION

    @field_validator("kind", mode="before")
    @classmethod
    def _prefer_builtin_kind(cls, value: object) -> object:
        return normalize_data_plane_section_kind(value)


class AgentDataPlane(DeferredBoundaryModel):
    """Frozen Job-derived Data Plane half projected before the namespace exists.

    The live-namespace sections (functions/handles/variables) are NOT held
    here: they have a single authority, the sandbox
    ``AgentDataPlaneNamespaceObservation``, and are composed with this half only
    at render time. Keeping them off this model removes the former placeholder
    intermediate that claimed empty namespace sections it never really had.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context: AgentDataPlaneContext
    filesystem: AgentDataPlaneFilesystem = AgentDataPlaneFilesystem()
    active_subscriptions: tuple[ContextSubscriptionObservation, ...] = ()
    # Every declared data-plane surface's resolved content, in declaration
    # order: AGENTS.md and the Memory index arrive here on the same terms a
    # third-party declaration does. Always re-resolved at prompt assembly,
    # never cached, never persisted on this model.
    contributions: tuple[AgentDataPlaneContribution, ...] = ()
    skills: tuple[AgentDataPlaneSkill, ...]
    code_history: str | None = None
    # The Agent-authored summary that replaced the prefix of this Task's own
    # conversation, on a run whose retained-turn window is unbounded. `None`
    # on every run that indexes Code History instead, which is every run that
    # can read its compacted Steps back (COMPACTION-001).
    compacted_transcript: str | None = None
    timezone_policy: TimezonePolicy

    @field_validator(
        "skills",
        "contributions",
        "active_subscriptions",
        mode="before",
    )
    @classmethod
    def _require_ordered_sections(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return _require_tuple(
            value,
            location=f"AgentDataPlane.{info.field_name or 'section'}",
        )


@unique
class TranscriptPresentation(StrEnum):
    """How one run's transcript presents runtime state to the model.

    ``STATE_PROJECTING`` renders the automatic directory: variable values,
    function and Handle inventories, subscription and memory indexes, Code
    History, and namespace-recovery notices. ``ORDINARY_TRANSCRIPT`` withholds
    that directory. It is derived from the closed ablation configuration, not
    a second user setting, and a record that does not state it keeps the
    projecting presentation it was written under.
    """

    STATE_PROJECTING = "state_projecting"
    ORDINARY_TRANSCRIPT = "ordinary_transcript"


class AgentPromptWindowPolicy(DeferredBoundaryModel):
    """Resolved execution settings controlling retained and indexed history.

    Code History compaction is no longer decided from a character ceiling
    here: the token-based trigger (TOKEN-BUDGET-001) reads settings and
    recorded usage the runtime resolves at decision time, not a field on this
    Agent-visible policy (TOKEN-BUDGET-004).

    ``transcript_presentation`` is frozen with the window. Callers that do not
    state it keep the projecting presentation, which is what a record written
    before the field existed means.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # The configured bound, whose meaning is unchanged: how many most recent
    # prior turns a bounded or jumping window retains at minimum, where zero
    # retains none. Read only through `retained_turn_window`, which is what
    # decides whether this run states a bound at all.
    observation_window: int = Field(ge=0)
    code_context_keep_steps: int = Field(ge=0)
    retained_turn_window_mode: RetainedTurnWindowMode
    # Jumping-only: present exactly when retained_turn_window_mode is
    # JUMPING, absent otherwise.
    ceiling: int | None = Field(default=None, ge=0)
    floor: int | None = Field(default=None, ge=0)
    # Whether a retained Step's execute_python call is replayed as the native
    # call it was, paired with its observation as the call's result.
    replay_retained_calls: bool
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    )

    @classmethod
    def for_recorded_window(
        cls,
        window: RetainedTurnWindow,
        *,
        replay_retained_calls: bool,
        transcript_presentation: TranscriptPresentation = (
            TranscriptPresentation.STATE_PROJECTING
        ),
    ) -> Self:
        """The policy one Step ran under, from the window it recorded.

        `observation_window` mirrors the window's own bound rather than a
        re-read setting, so `retained_turn_window` reproduces exactly that
        window. `code_context_keep_steps` has no reader on this policy and is
        0.
        """

        return cls(
            observation_window=window.bound or 0,
            code_context_keep_steps=0,
            retained_turn_window_mode=window.mode,
            ceiling=window.ceiling,
            floor=window.floor,
            replay_retained_calls=replay_retained_calls,
            transcript_presentation=transcript_presentation,
        )

    def retained_turn_window(self) -> RetainedTurnWindow:
        """The one window value every reader of this policy applies.

        A counted window remains counted, including the last-resort narrowing
        of an unbounded prompt. A jumping window keeps its exact recorded floor.
        """

        return RetainedTurnWindow(
            mode=self.retained_turn_window_mode,
            bound=None
            if self.retained_turn_window_mode is RetainedTurnWindowMode.UNBOUNDED
            else self.observation_window,
            ceiling=self.ceiling,
            floor=self.floor,
        )


class AgentContext(DeferredBoundaryModel):
    """Frozen agent input containing static definition and visible Messages only."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    definition: AgentDefinition
    data_plane: AgentDataPlane
    visible_messages: tuple[AgentVisibleMessage, ...]

    @field_validator("visible_messages", mode="before")
    @classmethod
    def _require_ordered_visible_messages(cls, value: object) -> object:
        return _require_tuple(value, location="AgentContext.visible_messages")


__all__ = [
    "AgentCapability",
    "AgentCapabilityMember",
    "AgentCapabilityMemberKind",
    "AgentContext",
    "AgentDataPlane",
    "AgentDataPlaneBufferOverLimitOmission",
    "AgentDataPlaneCheckpointOmission",
    "AgentDataPlaneContext",
    "AgentDataPlaneContribution",
    "AgentDataPlaneFilesystem",
    "AgentDataPlaneFunction",
    "AgentDataPlaneHandleObservation",
    "AgentDataPlaneHandleOperation",
    "AgentDataPlaneHandleRecovery",
    "AgentDataPlaneLostValueGraph",
    "AgentDataPlaneNamespaceObservation",
    "AgentDataPlaneNamespaceRecovery",
    "AgentDataPlaneSection",
    "AgentDataPlaneSectionKind",
    "AgentDataPlaneSectionKindValue",
    "AgentDataPlaneSkill",
    "AgentDataPlaneUnserializableOmission",
    "AgentDataPlaneVariable",
    "AgentDefinition",
    "AgentHandleRecoveryOutcome",
    "AgentInterruptedCall",
    "AgentInterruptedCallOutcome",
    "AgentNamespaceUnrestoredReason",
    "AgentPromptWindowPolicy",
    "CheckpointOmissionKind",
    "SectionPlacement",
    "TimezonePolicy",
    "TranscriptPresentation",
    "data_plane_sections_at",
    "normalize_data_plane_section_kind",
]

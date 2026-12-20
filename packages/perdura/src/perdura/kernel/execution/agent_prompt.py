"""Pure Agent conversation rendering from canonical mailbox projections."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentContext,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneNamespaceRecovery,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
    TranscriptPresentation,
    data_plane_sections_at,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    MediaRefBlock,
)
from perdura.abi.tool.catalog import render_capability_catalog
from perdura.kernel.execution.agent_call_result import answered_call_result
from perdura.kernel.execution.agent_capability_block import render_static_prompt
from perdura.kernel.execution.agent_observation_fold_replay import retained_observations
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    render_call_result,
    render_observations,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_media import (
    PromptContentSegment,
    content_segment_media,
    interleaved_user_content,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    AgentDataPlaneNamespaceRenderedSections,
    agent_namespace_paths,
)
from perdura.kernel.execution.agent_prompt_rendering import (
    AgentVisibleMessageRenderedSections,
    build_data_plane_sections,
    render_agent_visible_message_sections,
    render_data_plane_sections,
    render_mailbox,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    ContextPrefix,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.agent_prompt_state_form import build_current_state
from perdura.kernel.execution.agent_prompt_support import (
    validate_prior_turns as _validate_prior_turns,
)
from perdura.kernel.execution.agent_prompt_turn_visibility import (
    cleared_before_anchor,
    newest_full_anchor_index,
)
from perdura.kernel.execution.agent_provider_message import (
    NO_OBSERVATION,
    AgentProviderMessage,
    AgentProviderRole,
    ObservationParts,
    append_completion,
    call_precedes,
    joined_message_text,
    replayed_call_messages,
    turn_user_content,
)
from perdura.kernel.execution.invocation_boundary import InvocationBoundary
from perdura.kernel.execution.transcript_presentation import present_sections
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import MessageId, OccurredAt, StepSeq
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

AGENT_PROMPT_CONTRACT_VERSION = 1
SEGMENT_SEPARATOR = "\n\n"


class ContextSegmentsPrompt(BaseModel):
    """One inference's context, laid out as its five sections.

    The system section is the snapshot's static prompt. ``agent`` is the rest
    of the system section that names this Context; with ``standing`` and
    ``history`` it forms the first user message, whose three ends are the
    cache breakpoints. ``volatile`` -- the tail, current state and this
    inference's input -- is the second user message and changes freely.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str = Field(min_length=1)
    standing: str = Field(min_length=1)
    history: str = Field(min_length=1)
    volatile: str = Field(min_length=1)
    # The images this inference's input carries, sent after the volatile text.
    media: tuple[MediaRefBlock, ...] = ()

    @property
    def stable(self) -> str:
        return SEGMENT_SEPARATOR.join((self.agent, self.standing, self.history))

    @property
    def standing_end(self) -> int:
        return len(self.agent) + len(SEGMENT_SEPARATOR) + len(self.standing)


class AgentPromptSnapshot(BaseModel):
    """Immutable structured request facts recorded before Provider inference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_version: int = Field(
        ge=AGENT_PROMPT_CONTRACT_VERSION, le=AGENT_PROMPT_CONTRACT_VERSION
    )
    static_prompt_content: str = Field(min_length=1)
    capability_instruction: str | None = None
    capabilities: tuple[AgentCapability, ...] = ()
    context_prefix: ContextPrefix
    current_state: CurrentState | None
    retained_turns: tuple[AgentGenerationTurn, ...]
    # Whether a live definition/capability change differs from the frozen front.
    # Its actual content travels as state deltas, never as a repeated notice.
    definition_change_pending: bool
    # Empty only on a transcript Step that adds no Requester line.
    current_mailbox_content: str
    # Ordered media blocks the current Step's mailbox carries; empty on a
    # text-only Step.
    current_mailbox_media: tuple[MediaRefBlock, ...] = ()
    current_mailbox_segments: tuple[PromptContentSegment, ...] = ()
    observations_content: str = ""
    observations_media: tuple[MediaRefBlock, ...] = ()
    observation_segments: tuple[PromptContentSegment, ...] = ()
    # True when the observation above is the previous Step's call result
    # (`render_call_result`) rather than the plain observation form.
    observation_is_call_result: bool
    # The Step this prompt was assembled for, which the state segment's own
    # heading states. A display query without a resolved Step has no index.
    current_step_index: StepSeq | None
    current_inbox_message_ids: tuple[MessageId, ...]
    timezone_policy: TimezonePolicy
    namespace_observation: AgentDataPlaneNamespaceObservation | None
    current_visible_messages: tuple[AgentVisibleMessage, ...] | None
    # The window this assembly ran under, resolved per Step from execution
    # settings. Recorded rather than read back from live settings, which state
    # the current policy and not the one this Step was bounded by. A display
    # query without a resolved Step/window states None.
    window_policy: AgentPromptWindowPolicy | None
    # None when a display query carries no Dashboard-only assembly facts.
    dashboard_assembly: DashboardAssemblyFacts | None
    # An inference's five-section layout; when present it is the whole
    # request after the static prompt.
    context_segments: ContextSegmentsPrompt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def data_plane_sections(self) -> tuple[AgentDataPlaneSection, ...]:
        """The ordered definition and current-state sections."""

        state_sections = (
            () if self.current_state is None else self.current_state.sections
        )
        return (*self.context_prefix.sections, *state_sections)

    @property
    def data_plane_content(self) -> str:
        """Render Provider text from the sole structured section authority."""

        return render_data_plane_sections(self.data_plane_sections)

    @field_validator("current_inbox_message_ids")
    @classmethod
    def _require_unique_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("AgentPromptSnapshot: identity tuple must be unique")
        return value

    @model_validator(mode="after")
    def _require_state_segment_step_index(self) -> AgentPromptSnapshot:
        if self.current_step_index is not None or self.current_state is None:
            return self
        # A Step's state segment is headed by the Step it describes; only an
        # inference outside any Step, which has no window, states it bare.
        needs_step_index = self.current_state.form is StateSegmentForm.CHANGES or (
            bool(self.current_state.sections) and self.window_policy is not None
        )
        if needs_step_index:
            raise ValueError(
                "AgentPromptSnapshot: a Step's state segment, and any CHANGES "
                "form, is headed by the Step it describes, so it requires "
                "current_step_index"
            )
        return self

    @model_validator(mode="after")
    def _require_ordered_unique_retained_turns(self) -> AgentPromptSnapshot:
        indexes = tuple(int(turn.step_index) for turn in self.retained_turns)
        if indexes != tuple(sorted(set(indexes))):
            raise ValueError(
                "AgentPromptSnapshot.retained_turns requires strictly increasing "
                f"StepSeq values; indexes={indexes!r}"
            )
        step_ids = tuple(turn.step_id for turn in self.retained_turns)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError(
                "AgentPromptSnapshot.retained_turns requires unique StepIds; "
                f"step_ids={step_ids!r}"
            )
        return self

    @property
    def provider_messages(self) -> tuple[AgentProviderMessage, ...]:
        """Derive the exact Provider request from structured canonical facts."""

        return render_agent_provider_messages(self)


def render_agent_provider_messages(
    snapshot: AgentPromptSnapshot,
) -> tuple[AgentProviderMessage, ...]:
    """Render the sole Provider-message projection for runtime and Dashboard.

    The definition segment travels with the oldest retained mailbox and the
    state segment with the current one. Mailbox, observations and completions
    replay verbatim. Under a window policy that
    replays retained calls, a retained Step whose successor is the next item
    renders its call, and that successor's recorded observation follows as
    the call's result rather than inside the successor's user message. Raw
    history is bounded by its recorded policy and full-state anchor here.
    """

    messages: list[AgentProviderMessage] = [
        AgentProviderMessage(
            role=AgentProviderRole.SYSTEM,
            content=snapshot.static_prompt_content,
        )
    ]
    segments = snapshot.context_segments
    if segments is not None:
        return (
            *messages,
            AgentProviderMessage(role=AgentProviderRole.USER, content=segments.stable),
            AgentProviderMessage(
                role=AgentProviderRole.USER,
                content=interleaved_user_content(
                    "",
                    (
                        PromptContentSegment(
                            text=segments.volatile, media=segments.media
                        ),
                    ),
                    (),
                    text=segments.volatile,
                    media=segments.media,
                ),
            ),
        )
    presentation = _snapshot_presentation(snapshot)
    definition_text = render_data_plane_sections(
        present_sections(snapshot.context_prefix.sections, presentation)
    )
    state_text = render_state_segment_text(snapshot)
    turns = snapshot.retained_turns
    if snapshot.window_policy is not None and snapshot.current_step_index is not None:
        turns = snapshot.window_policy.retained_turn_window().retain(turns)
    turns = cleared_before_anchor(turns, newest_full_anchor_index(turns))
    current_observation = ObservationParts(
        content=snapshot.observations_content,
        segments=snapshot.observation_segments,
        media=snapshot.observations_media,
    )
    if turns:
        # An item whose recorded observation is its predecessor's call result
        # answers that call right after it, instead of in its user message.
        answered = False
        for position, turn in enumerate(turns):
            observation = _turn_observation(turn, snapshot)
            state_prefix = _retained_turn_state_text(turn, presentation)
            messages.append(
                AgentProviderMessage(
                    role=AgentProviderRole.USER,
                    content=turn_user_content(
                        prefix=(
                            state_prefix
                            if position
                            else joined_message_text(definition_text, state_prefix)
                        ),
                        turn=turn,
                        observation=NO_OBSERVATION if answered else observation,
                    ),
                )
            )
            is_last = position == len(turns) - 1
            answered = (
                snapshot.observation_is_call_result
                if is_last
                else turns[position + 1].observation_is_call_result
            ) and call_precedes(
                turn.completion,
                step_index=turn.step_index,
                next_step_index=(
                    snapshot.current_step_index
                    if is_last
                    else turns[position + 1].step_index
                ),
            )
            if not answered or turn.completion is None:
                append_completion(messages, turn.completion)
                continue
            messages.extend(
                replayed_call_messages(
                    turn.completion,
                    current_observation
                    if is_last
                    else _turn_observation(turns[position + 1], snapshot),
                )
            )
        messages.append(
            AgentProviderMessage(
                role=AgentProviderRole.USER,
                content=_snapshot_user_content(
                    prefix=state_text,
                    snapshot=snapshot,
                    observation=NO_OBSERVATION if answered else current_observation,
                ),
            )
        )
        return tuple(messages)
    messages.append(
        AgentProviderMessage(
            role=AgentProviderRole.USER,
            content=_snapshot_user_content(
                prefix=joined_message_text(definition_text, state_text),
                snapshot=snapshot,
                observation=current_observation,
            ),
        )
    )
    return tuple(messages)


def _snapshot_presentation(snapshot: AgentPromptSnapshot) -> TranscriptPresentation:
    """The presentation this request was assembled under.

    A snapshot without a window policy is a display query. It keeps the
    projecting presentation, which is also what a record written before the
    field existed means.
    """

    policy = snapshot.window_policy
    if policy is None:
        return TranscriptPresentation.STATE_PROJECTING
    return policy.transcript_presentation


def _retained_turn_state_text(
    turn: AgentGenerationTurn,
    presentation: TranscriptPresentation,
) -> str:
    """A retained turn's state text for this request.

    A projecting presentation replays the recorded text verbatim (APPEND-001).
    An ordinary transcript replays that text only when the turn itself was
    recorded as an ordinary transcript. A turn recorded while state was
    projected, including one that does not state a presentation, is withheld
    as a whole. Current goal, API, Skill, model and invocation facts come
    from this Step's typed inputs, not from that withheld notice.
    """

    state = turn.state
    if state is None:
        return ""
    if presentation is not TranscriptPresentation.ORDINARY_TRANSCRIPT:
        return state.rendered_text
    if state.transcript_presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT:
        return state.rendered_text
    return ""


def render_state_segment_text(snapshot: AgentPromptSnapshot) -> str:
    """Render the current state segment for the Provider.

    A projecting FULL segment is `[State @ Step N]`. A projecting CHANGES
    segment is `[State Changes @ Step N]`, and that heading is sent even when
    nothing changed (APPEND-009). An ordinary transcript sends the admitted
    sections with no state, delta or anchor heading. When none are admitted,
    including an empty change, it sends no state text. The same function
    renders the current tail and the text a retained turn records.
    """

    state = snapshot.current_state
    if state is None:
        return ""
    presentation = _snapshot_presentation(snapshot)
    sections = present_sections(state.sections, presentation)
    if presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT:
        if not sections:
            return ""
        return render_data_plane_sections(sections, describe=False)
    if not state.sections and state.form is not StateSegmentForm.CHANGES:
        return ""
    step_index = snapshot.current_step_index
    if step_index is None:
        # An inference outside any Step states the current state as it is.
        body = render_data_plane_sections(sections)
        return f"[State]\n\n{body}" if body else "[State]"
    if state.form is StateSegmentForm.CHANGES:
        heading = f"[State Changes @ Step {int(step_index)}]"
        body = render_data_plane_sections(sections, describe=False)
        return f"{heading}\n\n{body}" if body else heading
    heading = f"[State @ Step {int(step_index)}]"
    body = render_data_plane_sections(sections)
    lead = heading
    return f"{lead}\n\n{body}" if body else lead


def _turn_observation(
    turn: AgentGenerationTurn,
    snapshot: AgentPromptSnapshot,
) -> ObservationParts:
    return ObservationParts(
        *retained_observations(
            turn,
            contract_version=snapshot.contract_version,
            current_step_index=snapshot.current_step_index,
        )
    )


def _snapshot_user_content(
    *,
    prefix: str,
    snapshot: AgentPromptSnapshot,
    observation: ObservationParts,
) -> str | tuple[JsonObject, ...]:
    text = joined_message_text(
        prefix,
        snapshot.current_mailbox_content,
        observation.content,
    )
    return interleaved_user_content(
        prefix,
        snapshot.current_mailbox_segments,
        observation.segments,
        text=text,
        media=(*snapshot.current_mailbox_media, *observation.media),
    )


def render_agent_prompt(
    *,
    context: AgentContext,
    run: RunRecord,
    step_index: StepSeq,
    prior_turns: tuple[AgentGenerationTurn, ...],
    window_policy: AgentPromptWindowPolicy,
    namespace: AgentDataPlaneNamespaceObservation,
    run_started_at: OccurredAt,
    dashboard_assembly: DashboardAssemblyFacts | None = None,
    require_complete_mailbox: bool = False,
    full_required: FullStateReason | None = None,
    call_result: CallResult | None = None,
    namespace_recovery: AgentDataPlaneNamespaceRecovery | None = None,
    invocation: InvocationBoundary | None = None,
) -> AgentPromptSnapshot:
    """Render the exact closed Agent request without reconstructing storage state.

    ``require_complete_mailbox`` refuses a rendering whose bounded mailbox
    section dropped an item. A special Step's selected mailbox is its whole
    input, so an omission there is a defect rather than a bound; the check
    lives here, where the omission is counted, rather than in a caller
    scanning the rendered text for identifiers the rendering no longer
    prints (IDENTIFIER-POLICY-001).

    ``full_required`` is Step admission's own decision (PROMPT-TAIL-009): a
    reason set ahead of rendering, read here rather than re-derived. The
    renderer decides ``NO_ANCHOR`` from what this rendering finds, and
    ``INTERRUPTED_NAMESPACE`` from a recovery fact that says the interrupted
    Step did not save its names.

    ``run_started_at`` is retained as a projection input; me.started_at is
    readable in Python rather than repeated in the prompt.

    ``call_result`` is the previous Step's call result when that call is
    replayed; it is this Step's observation, and ``context`` then holds only
    the Mailbox items that call did not produce.

    ``invocation`` supplies model changes only. Namespace loss has its own
    state section, independent of execution boundaries.
    """

    _validate_prior_turns(prior_turns=prior_turns, current=step_index)
    namespace = agent_namespace_paths(namespace, context.data_plane.filesystem)
    retained_turns = window_policy.retained_turn_window().retain(prior_turns)
    anchor_index = newest_full_anchor_index(retained_turns)
    frozen_definition = (
        retained_turns[0].definition
        if retained_turns and anchor_index is not None
        else None
    )
    if retained_turns and retained_turns[0].definition is None:
        raise ValueError(
            "render_agent_prompt: retained floor requires its recorded definition; "
            f"floor_step_id={retained_turns[0].step_id!r} "
            f"step_index={int(step_index)!r}"
        )
    presentation = window_policy.transcript_presentation
    data_plane_sections = build_data_plane_sections(
        plane=context.data_plane,
        run=run,
        namespace=namespace,
        run_started_at=run_started_at,
        namespace_recovery=namespace_recovery,
        invocation=invocation,
        presentation=presentation,
    )
    live_definition = render_static_prompt(
        context.definition, data_plane=context.data_plane
    )
    definition_change_pending = False
    if frozen_definition is None:
        static_prompt_content = live_definition
        capability_instruction = context.definition.capability_instruction or None
        capabilities = (*context.definition.capabilities,)
        context_prefix = ContextPrefix(
            sections=data_plane_sections_at(
                data_plane_sections, SectionPlacement.DEFINITION
            )
        )
    else:
        # APPEND-012: the oldest retained turn -- the current floor, the same
        # physical Step across this whole cycle -- already carries what the
        # front looked like when it was last rebuilt. Reusing it verbatim,
        # rather than rebuilding from live Data Plane state, is what keeps a
        # mid-cycle Plugin activation or File policy change from rewriting the front
        # before the next floor advance; Instructions is state, not front.
        # An ordinary request replaces a front recorded while state was
        # projected, including a record that does not state a presentation.
        # The replacement is the live definition, so the change notice is a
        # comparison of admitted typed sections and not a copy of the old
        # directory. A front recorded as an ordinary transcript stays frozen.
        replace_projecting_front = (
            presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT
            and frozen_definition.transcript_presentation
            is TranscriptPresentation.STATE_PROJECTING
        )
        if replace_projecting_front:
            static_prompt_content = live_definition
            capability_instruction = context.definition.capability_instruction or None
            capabilities = (*context.definition.capabilities,)
            context_prefix = ContextPrefix(
                sections=data_plane_sections_at(
                    data_plane_sections, SectionPlacement.DEFINITION
                )
            )
        else:
            static_prompt_content = frozen_definition.static_prompt_content
            capability_instruction = frozen_definition.capability_instruction
            capabilities = frozen_definition.capabilities
            context_prefix = ContextPrefix(
                sections=present_sections(frozen_definition.sections, presentation)
            )
        # Detected by comparison, not by a second reducer-side authority: the
        # same pure functions that would rebuild the front from scratch, run
        # again against live state, compared to what is actually being sent.
        # No later than the Step after the one the change landed on --
        # APPEND-012's relaxed timing is what keeps this comparison entirely
        # inside the function that already decides whether to reuse or
        # rebuild, needing no wiring into job_change.py or any Job command
        # reducer.
    previous_state = retained_turns[-1].state if retained_turns else None
    # The frozen front is what teaches a signed signature. Once the admitted
    # catalog drops that contract, reuse would keep teaching it until the
    # floor advances. Render this admission from the live catalog instead. An
    # addition without a withdrawal still waits for the floor. Do not add a
    # paragraph that restates the catalog or says the contract is prohibited.
    front_rebuilt = frozen_definition is not None and _signed_contracts_dropped(
        frozen_definition.capabilities, context.definition.capabilities
    )
    if front_rebuilt:
        static_prompt_content = live_definition
        capability_instruction = context.definition.capability_instruction or None
        capabilities = (*context.definition.capabilities,)
    live_sections = data_plane_sections_at(
        data_plane_sections, SectionPlacement.DEFINITION
    )
    mutable_kinds = {
        AgentDataPlaneSectionKind.CONTEXT,
        AgentDataPlaneSectionKind.CODE_HISTORY,
        AgentDataPlaneSectionKind.COMPACTED_TRANSCRIPT,
    }
    old_definition = tuple(
        item for item in context_prefix.sections if item.kind not in mutable_kinds
    )
    new_definition = tuple(
        item for item in live_sections if item.kind not in mutable_kinds
    )
    definition_change_pending = frozen_definition is not None and (
        live_definition != static_prompt_content or old_definition != new_definition
    )
    if frozen_definition is not None:
        old_by_key = {
            (item.kind, item.title): item.body for item in context_prefix.sections
        }
        for item in live_sections:
            if (
                item.kind not in mutable_kinds
                or old_by_key.get((item.kind, item.title)) == item.body
            ):
                continue
            prior_lines = (old_by_key.get((item.kind, item.title)) or "").splitlines()
            body = (
                "\n".join(
                    line for line in item.body.splitlines() if line not in prior_lines
                )
                if item.kind is AgentDataPlaneSectionKind.CONTEXT
                else item.body
            )
            if body:
                data_plane_sections = (
                    *data_plane_sections,
                    item.model_copy(
                        update={
                            "kind": f"{item.kind}_changes",
                            "title": f"{item.title} Changes",
                            "body": body,
                            "placement": SectionPlacement.STATE,
                        }
                    ),
                )
    if definition_change_pending and frozen_definition is not None:
        data_plane_sections = (
            *data_plane_sections,
            AgentDataPlaneSection(
                kind="definition_change",
                title="Definition Changes",
                body=_definition_delta(
                    context.definition.capabilities
                    if front_rebuilt
                    else frozen_definition.capabilities,
                    context.definition.capabilities,
                    old_definition,
                    new_definition,
                ),
                placement=SectionPlacement.STATE,
            ),
        )
    visible_turns = cleared_before_anchor(retained_turns, anchor_index)
    current_state = build_current_state(
        step_index=step_index,
        sections=data_plane_sections_at(data_plane_sections, SectionPlacement.STATE),
        namespace=namespace,
        anchor_found=anchor_index is not None,
        previous=previous_state,
        full_required=full_required,
        recovery=namespace_recovery,
        presentation=presentation,
    )
    mailbox = render_mailbox(
        context,
        step_index=step_index,
        window_jumped=bool(prior_turns) and anchor_index is None,
        viewer_context_id=run.invocation.context_id,
        namespace=namespace,
    )
    observations = (
        render_observations(context, step_index=step_index)
        if call_result is None
        else render_call_result(
            answered_call_result(
                call_result,
                retained_turns=retained_turns,
                step_index=step_index,
                mailbox=context.visible_messages,
            )
        )
    )
    if require_complete_mailbox and mailbox.omitted:
        raise ValueError(
            "render_agent_prompt: this Step requires its complete selected "
            f"mailbox; omitted_items={mailbox.omitted} "
            f"step_index={int(step_index)}"
        )
    current_mailbox = mailbox.text
    current_inbox_ids = tuple(
        visible.meta.message_id for visible in context.visible_messages
    )
    return AgentPromptSnapshot(
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=static_prompt_content,
        capability_instruction=capability_instruction,
        capabilities=capabilities,
        context_prefix=context_prefix,
        current_state=current_state,
        retained_turns=visible_turns,
        definition_change_pending=definition_change_pending,
        current_mailbox_content=current_mailbox,
        current_mailbox_media=content_segment_media(mailbox.items),
        current_mailbox_segments=mailbox.items,
        observations_content=observations.text,
        observations_media=observations.media,
        observation_segments=observations.items,
        observation_is_call_result=call_result is not None,
        current_step_index=step_index,
        current_inbox_message_ids=current_inbox_ids,
        timezone_policy=context.data_plane.timezone_policy,
        # Projections state the location-independent attachment suffix.
        # Rendering expands that suffix with the Task private root.
        current_visible_messages=context.visible_messages,
        window_policy=window_policy,
        namespace_observation=namespace,
        dashboard_assembly=dashboard_assembly,
    )


def _signed_contracts_dropped(
    previous: tuple[AgentCapability, ...], current: tuple[AgentCapability, ...]
) -> bool:
    """Whether ``current`` no longer signs a contract ``previous`` taught."""

    return bool(_signed_contract_names(previous) - _signed_contract_names(current))


def _signed_contract_names(capabilities: tuple[AgentCapability, ...]) -> set[str]:
    """Qualified names whose signatures the static catalog prints."""

    names: set[str] = set()
    for capability in capabilities:
        if capability.kind == "primitive" and capability.signature:
            names.add(capability.name)
        for member in capability.members:
            if member.catalog_signed:
                names.add(f"{capability.name}.{member.name}")
            for nested in member.members:
                if nested.catalog_signed:
                    names.add(f"{member.name}.{nested.name}")
    return names


def _definition_delta(
    previous: tuple[AgentCapability, ...],
    current: tuple[AgentCapability, ...],
    old_sections: tuple[AgentDataPlaneSection, ...],
    new_sections: tuple[AgentDataPlaneSection, ...],
) -> str:
    old = {item.name: item for item in previous}
    new = {item.name: item for item in current}
    lines = [f"# Removed: {name}" for name in old if name not in new]
    for name, item in new.items():
        if old.get(name) != item:
            lines.extend(render_capability_catalog((item,)))
    prior = {(item.kind, item.title): item.body for item in old_sections}
    for item in new_sections:
        if prior.get((item.kind, item.title)) != item.body:
            lines.append(f"[{item.title}]\n{item.body}")
    return (
        "\n".join(lines)
        or "# Instructions changed; the complete text appears when the window is rebuilt."
    )


__all__ = [
    "AGENT_PROMPT_CONTRACT_VERSION",
    "AgentDataPlaneNamespaceRenderedSections",
    "AgentGenerationTurn",
    "AgentPromptSnapshot",
    "AgentProviderMessage",
    "AgentProviderRole",
    "AgentVisibleMessageRenderedSections",
    "ContextPrefix",
    "ContextSegmentsPrompt",
    "CurrentState",
    "render_agent_prompt",
    "render_agent_provider_messages",
    "render_agent_visible_message_sections",
    "render_state_segment_text",
]
